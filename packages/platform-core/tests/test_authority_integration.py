"""Opt-in PostgreSQL authority/approval/permit tests; no live tool execution.

The mission fixture supplies non-governance lifecycle facts and the PEP fixture
supplies local synthetic path/lease/budget measurements. All authority facts,
policy decisions, approvals, epoch fencing and quota transitions are real DB
operations, not mocked authority.
"""

import asyncio
import os
from dataclasses import dataclass
from datetime import timedelta
from uuid import uuid4

import pytest
from aeo_contracts.authority import AssetPolicy, AuthorityPolicy, RuntimeFacts
from aeo_contracts.budgets import (
    AccountSpec,
    BudgetScope,
    BudgetSettlement,
    BudgetUnits,
    ReservationStatus,
)
from aeo_contracts.goals import MeasurementSample
from aeo_contracts.governance import (
    DRAFT_ACTIONS,
    ActionKind,
    ActionRequest,
    ActionTarget,
    ControlMode,
    ControlScope,
    DataClass,
    DecisionOutcome,
    Environment,
    ExecutionOutcome,
    GovernanceControl,
    Principal,
    PrincipalType,
    RiskClass,
    WarrantStatus,
    contract_digest,
    digest_tool_arguments,
)
from aeo_contracts.missions import MissionState
from aeo_platform.authority import (
    AuthorityError,
    AuthorityErrorCode,
    activate_control,
    activate_mission_warrant,
    clear_control,
    database_clock,
    decide_approval,
    evaluate_mission_eligibility,
    get_authority_status,
    list_pending_approvals,
    publish_policy,
)
from aeo_platform.authority_gateway import PostgresAuthorizationStore
from aeo_platform.authority_models import (
    AuthorityApproval,
    AuthorityControl,
    AuthorityDecision,
    AuthorityPermit,
    AuthorityPolicyVersion,
    AuthorityWarrant,
    PlatformAdmin,
    TenantAuthority,
)
from aeo_platform.budget_models import BudgetAccount, BudgetReservation
from aeo_platform.budgets import get_budget_reservation, provision_budget_account
from aeo_platform.goal_models import GoalMeasurement
from aeo_platform.goals import record_goal_measurement
from aeo_platform.governance import GatewayAuthorizer
from aeo_platform.models import AuditEvent, Goal, User
from mission_test_fixtures import ARTIFACT, EVIDENCE, sample_checkpoint, sample_warrant
from sqlalchemy import func, select, text, update
from test_missions_integration import FixtureGate, ledger  # noqa: F401

DATABASE_URL = os.getenv("AEO_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not DATABASE_URL, reason="Set AEO_TEST_DATABASE_URL to a disposable migrated PostgreSQL DB"
)
S = MissionState


class GovernanceGate(FixtureGate):
    def __init__(self, proposed):
        super().__init__()
        self.proposed = proposed

    async def resolve(self, session, *, context, mission, command):
        facts = await super().resolve(session, context=context, mission=mission, command=command)
        if (
            mission is not None
            and mission.state is S.ELIGIBILITY_CHECK
            and getattr(command, "target", None) is S.APPROVED
        ):
            result = await activate_mission_warrant(
                session, actor=context.actor, proposed_warrant=self.proposed
            )
            if result.warrant is None:
                raise AssertionError(
                    "fixture failed real eligibility: " + result.decision.reason_code
                )
            return facts.model_copy(
                update={
                    "warrant": result.warrant,
                    "eligibility_decision": result.decision,
                    "policy_decision_id": result.decision.decision_id,
                }
            )
        return facts


class FixtureRuntime:
    """Local trusted adapter stand-in. No identity or quota authority."""

    def __init__(self, quote=None):
        self.quote = quote or BudgetUnits(cost_microusd=10, requests=1, steps=1, seconds=2)
        self.paths = True
        self.available = True
        self.claim_quote = None

    async def resolve(self, session, *, request, phase):
        if not self.available:
            return None
        now = await database_clock(session)
        return RuntimeFacts(
            request_digest=contract_digest(request),
            args_digest=request.target.args_digest,
            observed_at=now,
            expires_at=now + timedelta(seconds=20),
            risk=RiskClass.R0,
            tool_args_validated=True,
            canonical_paths_verified=self.paths,
            sandbox_attested=True,
            data_policy_allowed=True,
            lease_available=True,
            rate_available=True,
            evidence_ready=True,
            reservation=self.claim_quote
            if phase == "claim" and self.claim_quote is not None
            else self.quote,
        )


@dataclass
class AuthorityHarness:
    ledger: object
    proposed: object
    policy: AuthorityPolicy
    reviewers: tuple[Principal, ...]
    runtime: FixtureRuntime

    @property
    def tenant(self):
        return self.ledger.tenant

    @property
    def owner(self):
        return self.ledger.actor

    @property
    def principal(self):
        return self.proposed.principal

    async def run(self, operation, **kwargs):
        return await self.ledger.run(operation, **kwargs)

    async def provision(self, policy=None):
        return await self.run(
            publish_policy, actor=self.owner, policy=policy or self.policy, expected_version=0
        )

    async def executing(self, *, provision=True):
        if provision:
            await self.provision()
        self.ledger.gate = GovernanceGate(self.proposed)
        return await self.ledger.executing()

    async def ready(self):
        view = await self.executing()
        view = (await self.ledger.checkpoint(view, sample_checkpoint(view))).mission
        for state in (S.VERIFYING, S.READY_TO_DELIVER):
            view = (await self.ledger.transition(view, state)).mission
        return view

    def request(self, kind=ActionKind.BRANCH_PATCH, **changes):
        target = ActionTarget(
            kind=kind,
            asset_id=self.ledger.asset,
            environment=Environment.SANDBOX,
            args_digest=digest_tool_arguments({"path": "src/example.py", "action": kind.value}),
            base_commit=self.proposed.base_commit,
            branch=self.proposed.branch,
            target_branch=self.proposed.base_branch if kind in DRAFT_ACTIONS else None,
            paths=("src/example.py",),
            artifact_digest=ARTIFACT if kind in DRAFT_ACTIONS else None,
        )
        return ActionRequest(
            principal=self.principal,
            mission_id=self.proposed.id,
            goal_id=self.proposed.goal_id,
            warrant_version=self.proposed.version,
            plan_version=self.proposed.plan_version,
            policy_version=self.proposed.policy_version,
            target=target.model_copy(update=changes),
        )

    def gateway(self, operation_id=None, *, runtime=None, principal=None):
        store = PostgresAuthorizationStore(
            self.ledger.sessions,
            authenticated_principal=principal or self.principal,
            operation_id=operation_id or uuid4(),
            runtime_facts_resolver=self.runtime if runtime is None else runtime,
        )
        return GatewayAuthorizer(store), store

    async def approval(self, decision, actor=None, *, approve=True, digest=None):
        return await self.run(
            decide_approval,
            actor=actor or self.reviewers[0],
            decision_id=decision.decision_id,
            expected_binding_digest=digest or contract_digest(decision.binding),
            approve=approve,
        )

    async def hold(self, permit):
        async with self.ledger.sessions() as session:
            row = await session.get(AuthorityPermit, permit.permit_id)
            return row, await get_budget_reservation(
                session, tenant_id=self.tenant, reservation_id=row.budget_reservation_id
            )

    async def control(self, mode, *, global_scope=False):
        control = GovernanceControl(
            id=uuid4(),
            mode=mode,
            scope=ControlScope()
            if global_scope
            else ControlScope(
                tenant_id=self.tenant,
                mission_id=self.proposed.id,
            ),
        )
        await self.run(activate_control, actor=self.owner, control=control)
        return control


@pytest.fixture
async def authority(ledger):  # noqa: F811
    reviewer_ids = (uuid4(), uuid4())
    reviewers = tuple(
        Principal(id=user, tenant_id=ledger.tenant, type=PrincipalType.HUMAN_USER)
        for user in reviewer_ids
    )
    async with ledger.sessions() as session:
        async with session.begin():
            now = await database_clock(session)
            proposed = sample_warrant(ledger.spec, now=now).model_copy(
                update={
                    "status": WarrantStatus.PROPOSED,
                    "policy_version": 1,
                }
            )
            await session.execute(
                text(
                    "UPDATE identity.memberships SET role='admin' WHERE tenant_id=:tenant AND user_id=:user"
                ),
                {"tenant": ledger.tenant, "user": ledger.owner},
            )
            await session.execute(
                update(Goal).where(Goal.id == ledger.goal).values(last_reviewed_at=now)
            )
            session.add(
                GoalMeasurement(
                    id=uuid4(),
                    tenant_id=ledger.tenant,
                    goal_id=ledger.goal,
                    goal_version=1,
                    metric_key="ci_rate",
                    measured_at=now - timedelta(seconds=1),
                    source_ref="fixture",
                    observed_value={"window": "7d", "value": 0.9, "sample_count": 3},
                )
            )
            for user in reviewer_ids:
                session.add(
                    User(
                        id=user,
                        email=f"{user.hex}@example.invalid",
                        display_name="Reviewer fixture",
                    )
                )
            await session.flush()
            for user in reviewer_ids:
                await session.execute(
                    text(
                        "INSERT INTO identity.memberships (id,tenant_id,user_id,role) VALUES (:id,:tenant,:user,'reviewer')"
                    ),
                    {"id": uuid4(), "tenant": ledger.tenant, "user": user},
                )
            for principal, permissions in (
                (ledger.actor, ("repo_read",)),
                *((reviewer, ("repo_read", "repo_approve")) for reviewer in reviewers),
                (proposed.principal, ("repo_read", "branch_write", "run_tests", "create_pr")),
            ):
                for permission in permissions:
                    await session.execute(
                        text(
                            "INSERT INTO identity.asset_acl (id,tenant_id,asset_id,principal_type,principal_id,permission) "
                            "VALUES (:id,:tenant,:asset,:type,:principal,:permission)"
                        ),
                        {
                            "id": uuid4(),
                            "tenant": ledger.tenant,
                            "asset": ledger.asset,
                            "type": principal.type.value,
                            "principal": principal.id,
                            "permission": permission,
                        },
                    )
            for scope, scope_id, goal_id, version, month in (
                (BudgetScope.TENANT_MONTH, ledger.tenant, None, None, now.date().replace(day=1)),
                (BudgetScope.GOAL_MONTH, ledger.goal, ledger.goal, 1, now.date().replace(day=1)),
                (BudgetScope.MISSION, proposed.id, ledger.goal, 1, None),
            ):
                await provision_budget_account(
                    session,
                    AccountSpec(
                        tenant_id=ledger.tenant,
                        scope=scope,
                        scope_id=scope_id,
                        goal_id=goal_id,
                        goal_version=version,
                        month_start=month,
                        limits=BudgetUnits(cost_microusd=100, requests=10, steps=10, seconds=100),
                    ),
                )
    policy = AuthorityPolicy(
        organization_scope=proposed.scope,
        assets=(
            AssetPolicy(
                asset_id=ledger.asset,
                scope=proposed.scope,
                data_class=DataClass.INTERNAL,
                protected_paths=("security/**",),
                approval_actions=(ActionKind.CREATE_PR,),
                approval_count=2,
            ),
        ),
    )
    harness = AuthorityHarness(ledger, proposed, policy, reviewers, FixtureRuntime())
    try:
        yield harness
    finally:
        async with ledger.sessions() as session:
            async with session.begin():
                # Only delete this fixture's data. Global controls created by
                # this fixture are tagged by created_by and cleared/removed.
                await session.execute(
                    AuthorityControl.__table__.delete().where(
                        (AuthorityControl.tenant_id == ledger.tenant)
                        | (AuthorityControl.created_by == ledger.owner)
                    )
                )
                for model in (
                    AuthorityPermit,
                    AuthorityApproval,
                    AuthorityWarrant,
                    AuthorityDecision,
                    TenantAuthority,
                    AuthorityPolicyVersion,
                    BudgetReservation,
                    BudgetAccount,
                    GoalMeasurement,
                ):
                    await session.execute(
                        model.__table__.delete().where(model.tenant_id == ledger.tenant)
                    )
                await session.execute(
                    PlatformAdmin.__table__.delete().where(PlatformAdmin.user_id == ledger.owner)
                )
                await session.execute(
                    text("DELETE FROM identity.asset_acl WHERE tenant_id=:tenant"),
                    {"tenant": ledger.tenant},
                )
                await session.execute(
                    text(
                        "DELETE FROM identity.memberships WHERE tenant_id=:tenant AND user_id<>:owner"
                    ),
                    {"tenant": ledger.tenant, "owner": ledger.owner},
                )
                for user in reviewer_ids:
                    await session.execute(User.__table__.delete().where(User.id == user))


async def test_unprovisioned_denies_and_policy_requires_active_human_admin(authority):
    view = (await authority.ledger.create()).mission
    await authority.ledger.transition(view, S.ELIGIBILITY_CHECK)
    denied = await authority.run(
        evaluate_mission_eligibility, actor=authority.owner, proposed_warrant=authority.proposed
    )
    assert denied.outcome is DecisionOutcome.DENY
    with pytest.raises(AuthorityError) as exc:
        await authority.run(
            publish_policy,
            actor=authority.reviewers[0],
            policy=authority.policy,
            expected_version=0,
        )
    assert exc.value.code is AuthorityErrorCode.DENIED
    status = await authority.provision()
    assert status.policy_version == 1
    decision = await authority.run(
        evaluate_mission_eligibility, actor=authority.owner, proposed_warrant=authority.proposed
    )
    assert decision.outcome is DecisionOutcome.ALLOW


async def test_real_permit_budget_and_concurrent_single_claim(authority):
    await authority.executing()
    gateway, store = authority.gateway()
    request = authority.request()
    results = await asyncio.wait_for(
        asyncio.gather(gateway.authorize(request), gateway.authorize(request)), timeout=15
    )
    permitted = [result.permit for result in results if result.permit is not None]
    assert len(permitted) == 1, [result.decision.reason_code for result in results]
    permit = permitted[0]
    row, hold = await authority.hold(permit)
    assert row.state == "issued" and hold.status is ReservationStatus.RESERVED
    claims = await asyncio.wait_for(
        asyncio.gather(
            gateway.claim_for_execution(request, permit),
            gateway.claim_for_execution(request, permit),
        ),
        timeout=15,
    )
    assert claims.count(True) == 1
    assert (await authority.hold(permit))[1].status is ReservationStatus.STARTED
    assert await store.execution_current(permit)
    settlement = BudgetSettlement(
        actual=authority.runtime.quote, cost_measured=True, evidence_digest=EVIDENCE
    )
    assert await store.record_outcome(
        permit, outcome=ExecutionOutcome.SUCCEEDED, settlement=settlement, result_digest=ARTIFACT
    )
    assert await store.record_outcome(
        permit, outcome=ExecutionOutcome.SUCCEEDED, settlement=settlement, result_digest=ARTIFACT
    )
    row, hold = await authority.hold(permit)
    assert row.state == "settled" and hold.status is ReservationStatus.SETTLED
    assert not await store.execution_current(permit)
    assert not (await gateway.authorize(request)).permit
    async with authority.ledger.sessions() as session:
        events = tuple(
            await session.scalars(
                select(AuditEvent).where(
                    AuditEvent.tenant_id == authority.tenant,
                    AuditEvent.resource_type == "governance",
                )
            )
        )
        assert sum(event.action == "governance.action.intent" for event in events) == 1
        assert sum(event.action == "governance.action.outcome" for event in events) == 1


async def test_fresh_guardrail_breach_fences_live_and_unclaimed_permits(authority):
    await authority.executing()
    gateway, store = authority.gateway()
    request = authority.request()
    permit = (await gateway.authorize(request)).permit
    assert permit is not None
    assert await gateway.claim_for_execution(request, permit)
    assert await store.execution_current(permit)
    other_gateway, _ = authority.gateway()
    other = (await other_gateway.authorize(request)).permit
    assert other is not None
    # Fresh telemetry, but below the independently declared charter floor.
    async with authority.ledger.sessions.begin() as session:
        now = await database_clock(session)
        view = await record_goal_measurement(
            session,
            authority.tenant,
            authority.ledger.goal,
            MeasurementSample(
                metric_id="ci_rate",
                goal_version=1,
                source="fixture",
                window="7d",
                measured_at=now,
                value=0.4,
                sample_count=3,
            ),
            now=now,
        )
        assert view["health"]["measurements"][0]["reason"] == "fresh"
        assert view["health"]["guardrails"][0]["status"] == "breached"
        assert view["status"]["lifecycle"] == "degraded"
        assert not view["health"]["write_eligible"]
    assert not await store.execution_current(permit)
    assert not await other_gateway.claim_for_execution(request, other)
    fresh_gateway, _ = authority.gateway()
    assert not (await fresh_gateway.authorize(request)).permit
    assert (await authority.hold(permit))[1].status is ReservationStatus.STARTED
    async with authority.ledger.sessions() as session:
        audit = await session.scalar(
            select(AuditEvent).where(
                AuditEvent.tenant_id == authority.tenant,
                AuditEvent.action == "goal.degraded",
                AuditEvent.reason_code == "guardrail_breached",
            )
        )
        assert audit is not None
        assert audit.details["guardrails"][0]["value"] == 0.4


async def test_missing_runtime_facts_wrong_identity_protected_path_and_quota(authority):
    await authority.executing()
    request = authority.request()
    no_facts = FixtureRuntime()
    no_facts.available = False
    gateway, _ = authority.gateway(runtime=no_facts)
    assert (await gateway.authorize(request)).decision.outcome is DecisionOutcome.DENY
    spoofed, _ = authority.gateway(principal=authority.owner)
    assert not (await spoofed.authorize(request)).permit
    protected, _ = authority.gateway()
    assert not (await protected.authorize(authority.request(paths=("security/secret.py",)))).permit
    too_expensive, _ = authority.gateway(
        runtime=FixtureRuntime(BudgetUnits(cost_microusd=101, requests=1, steps=1, seconds=1))
    )
    assert not (await too_expensive.authorize(request)).permit
    async with authority.ledger.sessions() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(AuthorityPermit)
                .where(AuthorityPermit.tenant_id == authority.tenant)
            )
            == 0
        )


async def test_approval_exact_digest_dual_control_and_one_use(authority):
    view = await authority.ready()
    gateway, store = authority.gateway()
    request = authority.request(ActionKind.CREATE_PR)
    pending = await gateway.authorize(request)
    assert pending.decision.outcome is DecisionOutcome.REQUIRE_APPROVAL, (
        pending.decision.reason_code
    )
    requests = await authority.run(list_pending_approvals, actor=authority.reviewers[0])
    assert len(requests) == 1 and requests[0].binding_digest == contract_digest(
        pending.decision.binding
    )
    with pytest.raises(AuthorityError):
        await authority.approval(pending.decision, digest=EVIDENCE)
    with pytest.raises(AuthorityError):
        await authority.approval(pending.decision, actor=authority.owner)
    approval1 = await authority.approval(pending.decision)
    replay = await authority.approval(pending.decision)
    assert replay.response_id == approval1.response_id
    assert (await gateway.authorize(request)).decision.outcome is DecisionOutcome.REQUIRE_APPROVAL
    await authority.approval(pending.decision, actor=authority.reviewers[1])
    # Neither receipt nor approvals bypass the actual mission delivery phase.
    assert not (await gateway.authorize(request)).permit
    view = (await authority.ledger.transition(view, S.WAITING_APPROVAL)).mission
    view = (await authority.ledger.transition(view, S.DELIVERING)).mission
    permit_result = await gateway.authorize(request)
    assert permit_result.permit is not None, permit_result.decision.reason_code
    permit = permit_result.permit
    mutated = request.model_copy(
        update={"target": request.target.model_copy(update={"artifact_digest": EVIDENCE})}
    )
    assert not await gateway.claim_for_execution(mutated, permit)
    assert await gateway.claim_for_execution(request, permit)
    assert not await gateway.claim_for_execution(request, permit)
    assert not (await gateway.authorize(request)).permit
    async with authority.ledger.sessions() as session:
        rows = tuple(
            await session.scalars(
                select(AuthorityApproval).where(AuthorityApproval.tenant_id == authority.tenant)
            )
        )
        assert len(rows) == 2 and all(row.consumed_by == permit.permit_id for row in rows)


async def test_rejection_and_revoked_approval_cannot_grant(authority):
    await authority.ready()
    gateway, _ = authority.gateway()
    request = authority.request(ActionKind.CREATE_PR)
    pending = await gateway.authorize(request)
    assert pending.decision.outcome is DecisionOutcome.REQUIRE_APPROVAL
    await authority.approval(pending.decision, approve=False)
    with pytest.raises(AuthorityError):
        await authority.approval(pending.decision, actor=authority.reviewers[1])
    assert not (await gateway.authorize(request)).permit
    other, _ = authority.gateway()
    pending2 = await other.authorize(request)
    assert pending2.decision.outcome is DecisionOutcome.REQUIRE_APPROVAL
    await authority.approval(pending2.decision)
    control = await authority.control(ControlMode.STOP)
    with pytest.raises(AuthorityError):
        await authority.approval(pending2.decision, actor=authority.reviewers[1])
    await authority.run(clear_control, actor=authority.owner, control_id=control.id)
    with pytest.raises(AuthorityError):
        await authority.approval(pending2.decision, actor=authority.reviewers[1])


async def test_revocation_fences_claimed_and_unclaimed_permits_and_never_refunds_started(authority):
    await authority.executing()
    request = authority.request()
    first, store = authority.gateway()
    second, _ = authority.gateway()
    permit1 = (await first.authorize(request)).permit
    permit2 = (await second.authorize(request)).permit
    assert permit1 is not None and permit2 is not None
    assert await first.claim_for_execution(request, permit1)
    control = await authority.control(ControlMode.REVOKE)
    assert not await store.execution_current(permit1)
    assert not await second.claim_for_execution(request, permit2)
    row1, hold1 = await authority.hold(permit1)
    row2, hold2 = await authority.hold(permit2)
    assert row1.state == "cancel_requested" and hold1.status is ReservationStatus.STARTED
    assert row2.state == "revoked" and hold2.status is ReservationStatus.RESERVED
    assert not (await first.authorize(request)).permit
    new, _ = authority.gateway()
    assert not (await new.authorize(request)).permit
    with pytest.raises(AuthorityError):
        await authority.run(clear_control, actor=authority.owner, control_id=control.id)


async def test_identity_acl_aba_invalidates_old_permit(authority):
    await authority.executing()
    request = authority.request()
    gateway, _ = authority.gateway()
    permit = (await gateway.authorize(request)).permit
    assert permit is not None
    async with authority.ledger.sessions() as session:
        async with session.begin():
            params = {
                "tenant": authority.tenant,
                "asset": authority.ledger.asset,
                "principal": authority.principal.id,
            }
            await session.execute(
                text(
                    "DELETE FROM identity.asset_acl WHERE tenant_id=:tenant AND asset_id=:asset AND principal_id=:principal AND permission='branch_write'"
                ),
                params,
            )
            await session.execute(
                text(
                    "INSERT INTO identity.asset_acl (id,tenant_id,asset_id,principal_type,principal_id,permission) "
                    "VALUES (:id,:tenant,:asset,'agent_run',:principal,'branch_write')"
                ),
                {**params, "id": uuid4()},
            )
    assert not await gateway.claim_for_execution(request, permit)
    assert (await authority.hold(permit))[0].state == "revoked"
    fresh, _ = authority.gateway()
    new_permit = (await fresh.authorize(request)).permit
    assert new_permit is not None
    assert new_permit.binding.authority_epoch > permit.binding.authority_epoch


async def test_global_stop_requires_platform_admin_and_fences_current_permit(authority):
    await authority.executing()
    request = authority.request()
    gateway, _ = authority.gateway()
    permit = (await gateway.authorize(request)).permit
    assert permit is not None
    global_stop = GovernanceControl(id=uuid4(), mode=ControlMode.STOP, scope=ControlScope())
    with pytest.raises(AuthorityError):
        await authority.run(activate_control, actor=authority.owner, control=global_stop)
    async with authority.ledger.sessions() as session:
        async with session.begin():
            session.add(PlatformAdmin(user_id=authority.owner.id))
    # This test is opt-in and must only run against an isolated disposable DB.
    status = await authority.run(activate_control, actor=authority.owner, control=global_stop)
    try:
        assert global_stop in status.controls
        assert not await gateway.claim_for_execution(request, permit)
        fresh, _ = authority.gateway()
        assert not (await fresh.authorize(request)).permit
    finally:
        await authority.run(clear_control, actor=authority.owner, control_id=global_stop.id)
    assert not await gateway.claim_for_execution(request, permit)
    assert (await authority.hold(permit))[0].state == "revoked"
    fresh, _ = authority.gateway()
    assert (await fresh.authorize(request)).permit is not None


async def test_policy_change_invalidates_previous_warrant_and_permit(authority):
    await authority.executing()
    request = authority.request()
    gateway, _ = authority.gateway()
    permit = (await gateway.authorize(request)).permit
    assert permit is not None
    prior = await authority.run(get_authority_status, actor=authority.owner)
    changed = await authority.run(
        publish_policy, actor=authority.owner, policy=authority.policy, expected_version=1
    )
    assert changed.policy_version == 2 and changed.authority_epoch > prior.authority_epoch
    assert not await gateway.claim_for_execution(request, permit)
    fresh, _ = authority.gateway()
    assert not (await fresh.authorize(request)).permit


async def test_claim_rechecks_actual_runtime_and_budget_bound(authority):
    await authority.executing()
    request = authority.request()
    gateway, _ = authority.gateway()
    permit = (await gateway.authorize(request)).permit
    assert permit is not None
    authority.runtime.paths = False
    assert not await gateway.claim_for_execution(request, permit)
    authority.runtime.paths = True
    authority.runtime.claim_quote = BudgetUnits(cost_microusd=11, requests=1, steps=1, seconds=2)
    assert not await gateway.claim_for_execution(request, permit)
    row, hold = await authority.hold(permit)
    assert row.state == "issued" and hold.status is ReservationStatus.RESERVED
    authority.runtime.claim_quote = None
    assert await gateway.claim_for_execution(request, permit)


async def test_publish_draft_requires_both_actions_acls_and_mandatory_approval(authority):
    bad_scope = authority.proposed.scope.model_copy(update={"actions": (ActionKind.PUBLISH_DRAFT,)})
    bad_policy = AuthorityPolicy(
        organization_scope=bad_scope,
        assets=(
            AssetPolicy(
                asset_id=authority.ledger.asset,
                scope=bad_scope,
                data_class=DataClass.INTERNAL,
                protected_paths=("security/**",),
            ),
        ),
    )
    with pytest.raises(AuthorityError) as exc:
        await authority.provision(bad_policy)
    assert exc.value.code is AuthorityErrorCode.INVALID

    all_five = (
        ActionKind.READ_CODE,
        ActionKind.BRANCH_PATCH,
        ActionKind.RUN_TESTS,
        ActionKind.CREATE_PR,
        ActionKind.PUBLISH_DRAFT,
    )
    authority.ledger.spec = authority.ledger.spec.model_copy(
        update={
            "permissions": authority.ledger.spec.permissions.model_copy(
                update={"requested_actions": all_five}
            )
        }
    )
    publish_scope = authority.proposed.scope.model_copy(update={"actions": all_five})
    authority.proposed = authority.proposed.model_copy(update={"scope": publish_scope})
    authority.policy = AuthorityPolicy(
        organization_scope=publish_scope,
        assets=(
            AssetPolicy(
                asset_id=authority.ledger.asset,
                scope=publish_scope,
                data_class=DataClass.INTERNAL,
                protected_paths=("security/**",),
                approval_actions=(ActionKind.CREATE_PR, ActionKind.PUBLISH_DRAFT),
                approval_count=2,
            ),
        ),
    )
    await authority.provision()
    view = (await authority.ledger.create()).mission
    view = (await authority.ledger.transition(view, S.ELIGIBILITY_CHECK)).mission
    denied = await authority.run(
        evaluate_mission_eligibility, actor=authority.owner, proposed_warrant=authority.proposed
    )
    assert denied.outcome is DecisionOutcome.DENY

    async with authority.ledger.sessions() as session:
        async with session.begin():
            await session.execute(
                text(
                    "INSERT INTO identity.asset_acl (id,tenant_id,asset_id,principal_type,principal_id,permission) "
                    "VALUES (:id,:tenant,:asset,:type,:principal,'publish_branch')"
                ),
                {
                    "id": uuid4(),
                    "tenant": authority.tenant,
                    "asset": authority.ledger.asset,
                    "type": authority.principal.type.value,
                    "principal": authority.principal.id,
                },
            )
    authority.ledger.gate = GovernanceGate(authority.proposed)
    for state in (S.APPROVED, S.RESERVING, S.PLANNING, S.EXECUTING):
        view = (await authority.ledger.transition(view, state)).mission
    view = (await authority.ledger.checkpoint(view, sample_checkpoint(view))).mission
    for state in (S.VERIFYING, S.READY_TO_DELIVER):
        view = (await authority.ledger.transition(view, state)).mission

    gateway, store = authority.gateway()
    request = authority.request(ActionKind.PUBLISH_DRAFT)
    pending = await gateway.authorize(request)
    assert pending.decision.outcome is DecisionOutcome.REQUIRE_APPROVAL
    listed = await authority.run(list_pending_approvals, actor=authority.reviewers[0])
    assert len(listed) == 1 and listed[0].binding.action_kind is ActionKind.PUBLISH_DRAFT
    await authority.approval(pending.decision, actor=authority.reviewers[0])
    assert (await gateway.authorize(request)).decision.outcome is DecisionOutcome.REQUIRE_APPROVAL
    await authority.approval(pending.decision, actor=authority.reviewers[1])
    assert not (await gateway.authorize(request)).permit
    view = (await authority.ledger.transition(view, S.WAITING_APPROVAL)).mission
    view = (await authority.ledger.transition(view, S.DELIVERING)).mission
    allowed = await gateway.authorize(request)
    assert allowed.permit is not None
    assert await gateway.claim_for_execution(request, allowed.permit)
    assert await store.execution_current(allowed.permit)
    assert not await gateway.claim_for_execution(request, allowed.permit)
