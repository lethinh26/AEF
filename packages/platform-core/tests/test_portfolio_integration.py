"""Opt-in real PostgreSQL scheduler tests; no live runtime/process/credential work.

Mission eligibility uses the persisted authority service. Non-scheduler mission
transitions and independent stop observations use explicitly synthetic fixtures.
"""

import asyncio
import os
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from aeo_contracts.authority import AuthorityPolicy
from aeo_contracts.budgets import (
    AccountSpec,
    BudgetScope,
    BudgetSettlement,
    BudgetUnits,
    ReservationRequest,
    utc_month_start,
)
from aeo_contracts.goals import GoalSpec
from aeo_contracts.governance import (
    ActionKind,
    AutonomyLevel,
    ControlMode,
    RiskClass,
    WarrantStatus,
    contract_digest,
)
from aeo_contracts.missions import DeliveryKind, MissionPermissions, MissionState, PermissionMode
from aeo_contracts.portfolio import (
    LeaseState,
    PrioritySpec,
    ReconciliationProof,
    SchedulerConfig,
    ScheduleReason,
)
from aeo_platform.authority import database_clock
from aeo_platform.budget_models import BudgetReservation
from aeo_platform.budgets import (
    claim_budget,
    provision_budget_account,
    reserve_budget,
    settle_budget,
)
from aeo_platform.goal_models import GoalMeasurement, GoalVersion
from aeo_platform.models import Asset, Goal, OutboxEvent
from aeo_platform.portfolio import (
    PortfolioError,
    PortfolioErrorCode,
    acknowledge_attention,
    claim_resource_lease,
    get_portfolio_decision,
    get_resource_lease,
    heartbeat_resource_lease,
    list_attention_queue,
    publish_mission_priority,
    publish_scheduler_config,
    reconcile_resource_lease,
    request_lease_reconciliation,
    resource_lease_current,
    schedule_portfolio,
    sweep_resource_leases,
)
from aeo_platform.portfolio_models import (
    AttentionQueueRow,
    DecisionRecord,
    MissionPriorityVersion,
    ResourceLeaseEvent,
    ResourceLeaseRow,
    SchedulerConfigVersion,
)
from aeo_platform.portfolio_order import replay_schedule
from mission_test_fixtures import EVIDENCE, sample_spec, sample_warrant
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from test_authority_integration import GovernanceGate, authority  # noqa: F401
from test_missions_integration import ledger  # noqa: F401

DATABASE_URL = os.getenv("AEO_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not DATABASE_URL, reason="Set AEO_TEST_DATABASE_URL to a disposable migrated PostgreSQL DB"
)
S = MissionState
L = LeaseState
R = ScheduleReason
FLOOR = BudgetUnits(cost_microusd=10, requests=1, steps=1, seconds=2)
LIMIT = BudgetUnits(cost_microusd=100, requests=10, steps=10, seconds=100)


def config(**changes):
    return SchedulerConfig(
        **(
            dict(
                mission_slots=3,
                per_goal_slots=2,
                sandbox_slots=3,
                ci_slots=3,
                provider_slots=3,
                emergency_slots=0,
                lease_seconds=30,
                starvation_seconds=60,
                admission_floor=FLOOR,
            )
            | changes
        )
    )


class StopObserver:
    """Fixture-only observer; production must actually observe external state."""

    def __init__(self, *, stopped=True, match=True):
        self.stopped = stopped
        self.match = match

    async def resolve(self, session, *, actor, context):
        now = await database_clock(session)
        return ReconciliationProof(
            context_digest=context.digest if self.match else EVIDENCE,
            observed_at=now,
            expires_at=now + timedelta(seconds=20),
            evidence_digest=EVIDENCE,
            worker_stopped=self.stopped,
            sandbox_stopped=True,
            credentials_revoked=True,
            external_effects_reconciled=True,
        )


class Harness:
    def __init__(self, authority):  # noqa: F811
        self.authority = authority
        self.ledger = authority.ledger
        self.owner = authority.owner
        self.tenant = authority.tenant
        self.candidates = {}
        self.asset_rules = list(authority.policy.assets)
        self.candidates[authority.proposed.id] = (self.ledger, authority.proposed)

    async def run(self, operation, **kwargs):
        return await self.authority.run(operation, **kwargs)

    async def extra(self, *, new_goal=False, new_asset=False, read_only=False):
        """Prepare additional approved mission fixtures before policy provisioning."""
        goal_id = uuid4() if new_goal or new_asset else self.ledger.goal
        asset_id = uuid4() if new_asset else self.ledger.asset
        spec = sample_spec(tenant=self.tenant, goal=goal_id, asset=asset_id, human=self.owner.id)
        if read_only:
            spec = spec.model_copy(
                update={
                    "permissions": MissionPermissions(
                        mode=PermissionMode.READ_ONLY, requested_actions=(ActionKind.READ_CODE,)
                    ),
                    "delivery": DeliveryKind.REPORT,
                    "target": spec.target.model_copy(update={"branch": None}),
                    "constraints": spec.constraints.model_copy(update={"max_changed_files": 0}),
                }
            )
        async with self.ledger.sessions() as session:
            async with session.begin():
                now = await database_clock(session)
                proposed = sample_warrant(spec, now=now).model_copy(
                    update={
                        "status": WarrantStatus.PROPOSED,
                        "policy_version": 1,
                    }
                )
                if read_only:
                    proposed = proposed.model_copy(
                        update={
                            "scope": proposed.scope.model_copy(
                                update={
                                    "max_risk": RiskClass.R0,
                                    "max_autonomy": AutonomyLevel.A0,
                                }
                            )
                        }
                    )
                if new_asset:
                    session.add(
                        Asset(
                            id=asset_id,
                            tenant_id=self.tenant,
                            asset_type="repository",
                            name="Other fixture",
                            canonical_ref=f"fixture/{asset_id.hex}",
                            status="active",
                        )
                    )
                    await session.flush()
                    self.asset_rules.append(
                        self.authority.policy.assets[0].model_copy(
                            update={
                                "asset_id": asset_id,
                                "scope": self.authority.proposed.scope.model_copy(
                                    update={"asset_ids": (asset_id,)}
                                ),
                            }
                        )
                    )
                if goal_id != self.ledger.goal:
                    old = await session.get(GoalVersion, (self.ledger.goal, 1))
                    charter = GoalSpec.model_validate(old.spec).model_copy(
                        update={"asset_scope": (str(asset_id),)}
                    )
                    session.add(
                        Goal(
                            id=goal_id,
                            tenant_id=self.tenant,
                            owner_id=self.owner.id,
                            status="active",
                            current_version=1,
                            last_reviewed_at=now,
                        )
                    )
                    await session.flush()
                    session.add(
                        GoalVersion(
                            tenant_id=self.tenant,
                            goal_id=goal_id,
                            version=1,
                            spec=charter.model_dump(mode="json"),
                            created_by=self.owner.id,
                        )
                    )
                    await session.flush()
                    session.add(
                        GoalMeasurement(
                            id=uuid4(),
                            tenant_id=self.tenant,
                            goal_id=goal_id,
                            goal_version=1,
                            metric_key="ci_rate",
                            measured_at=now - timedelta(seconds=1),
                            source_ref="fixture",
                            observed_value={"window": "7d", "value": 0.9, "sample_count": 3},
                        )
                    )
                    await provision_budget_account(
                        session,
                        AccountSpec(
                            tenant_id=self.tenant,
                            scope=BudgetScope.GOAL_MONTH,
                            scope_id=goal_id,
                            goal_id=goal_id,
                            goal_version=1,
                            month_start=utc_month_start(now),
                            limits=LIMIT,
                        ),
                    )
                for principal, permissions in (
                    *(((self.owner, ("repo_read",)),) if new_asset else ()),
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
                                "tenant": self.tenant,
                                "asset": asset_id,
                                "type": principal.type.value,
                                "principal": principal.id,
                                "permission": permission,
                            },
                        )
                await provision_budget_account(
                    session,
                    AccountSpec(
                        tenant_id=self.tenant,
                        scope=BudgetScope.MISSION,
                        scope_id=spec.id,
                        goal_id=goal_id,
                        goal_version=1,
                        month_start=None,
                        limits=LIMIT,
                    ),
                )
        harness = replace(
            self.ledger, spec=spec, goal=goal_id, asset=asset_id, gate=GovernanceGate(proposed)
        )
        self.candidates[spec.id] = (harness, proposed)
        return spec.id

    async def approve_all(self):
        policy = AuthorityPolicy(
            organization_scope=self.authority.policy.organization_scope.model_copy(
                update={
                    "asset_ids": tuple(item.asset_id for item in self.asset_rules),
                }
            ),
            assets=tuple(self.asset_rules),
        )
        await self.authority.provision(policy)
        for harness, proposed in self.candidates.values():
            harness.gate = GovernanceGate(proposed)
            view = (await harness.create()).mission
            for state in (S.ELIGIBILITY_CHECK, S.APPROVED):
                view = (await harness.transition(view, state)).mission
        return self

    async def configure(self, spec=None, version=0):
        return await self.run(
            publish_scheduler_config,
            actor=self.owner,
            config=spec or config(),
            expected_version=version,
        )

    async def tick(self, operation_id=None):
        return await self.run(
            schedule_portfolio, actor=self.owner, operation_id=operation_id or uuid4()
        )

    async def priority(self, mission_id, **changes):
        return await self.run(
            publish_mission_priority,
            actor=self.owner,
            mission_id=mission_id,
            priority=PrioritySpec(**changes),
            expected_version=0,
        )

    async def lease(self, lease_id):
        return await self.run(get_resource_lease, actor=self.owner, lease_id=lease_id)

    async def claim(self, lease):
        return await self.run(
            claim_resource_lease, actor=lease.principal, lease_id=lease.id, fence=lease.fence
        )

    async def current(self, lease):
        return await self.run(
            resource_lease_current,
            actor=lease.principal,
            mission_id=lease.mission_id,
            lease_id=lease.id,
            fence=lease.fence,
        )

    async def cancel_mission(self, mission_id):
        harness, _ = self.candidates[mission_id]
        view = await harness.current()
        for state in (S.CANCEL_REQUESTED, S.COMPENSATING, S.CANCELLED):
            view = (await harness.transition(view, state)).mission

    async def reconcile(self, lease, resolver=None):
        return await self.run(
            reconcile_resource_lease,
            actor=self.owner,
            lease_id=lease.id,
            fence=lease.fence,
            expected_row_version=lease.row_version,
            resolver=resolver,
        )

    async def reserve(self, mission_id, quote=FLOOR):
        harness, _ = self.candidates[mission_id]
        return await self.run(
            reserve_budget,
            request=ReservationRequest(
                tenant_id=self.tenant,
                goal_id=harness.spec.goal_id,
                goal_version=1,
                mission_id=mission_id,
                operation_id=uuid4(),
                action_digest=contract_digest(harness.spec),
                amount=quote,
                lease_seconds=30,
            ),
        )


@pytest.fixture
async def portfolio(authority):  # noqa: F811
    harness = Harness(authority)
    try:
        yield harness
    finally:
        async with harness.ledger.sessions() as session:
            async with session.begin():
                for model in (
                    AttentionQueueRow,
                    ResourceLeaseEvent,
                    ResourceLeaseRow,
                    DecisionRecord,
                    MissionPriorityVersion,
                    SchedulerConfigVersion,
                ):
                    await session.execute(
                        model.__table__.delete().where(model.tenant_id == harness.tenant)
                    )


async def test_concurrent_two_goals_same_repo_serializes_and_replays(portfolio):
    other = await portfolio.extra(new_goal=True)
    await portfolio.approve_all()
    await portfolio.configure()
    await portfolio.priority(other, emergency=True, priority=100)
    operation_id = uuid4()
    results = await asyncio.wait_for(
        asyncio.gather(
            portfolio.tick(operation_id),
            portfolio.tick(operation_id),
        ),
        timeout=20,
    )
    assert {result.replayed for result in results} == {True, False}
    assert results[0].decision == results[1].decision
    decision = results[0].decision
    assert decision.selected_mission_ids == (other,)
    assert decision.outcomes[0].lease_id is not None
    assert decision.outcomes[1].reason is R.REPO_CONFLICT
    assert not decision.budget_reserved
    assert (await portfolio.candidates[other][0].current()).state is S.RESERVING
    assert (await portfolio.ledger.current()).state is S.APPROVED
    follow = await portfolio.tick()
    assert not follow.decision.selected_mission_ids
    assert follow.decision.supersedes == decision.id
    assert follow.decision.outcomes[0].reason is R.REPO_CONFLICT
    async with portfolio.ledger.sessions() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(BudgetReservation)
                .where(BudgetReservation.tenant_id == portfolio.tenant)
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(ResourceLeaseRow)
                .where(ResourceLeaseRow.tenant_id == portfolio.tenant)
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(OutboxEvent)
                .where(
                    OutboxEvent.tenant_id == portfolio.tenant,
                    OutboxEvent.aggregate_type == "portfolio_decision",
                )
            )
            == 2
        )


async def test_concurrent_distinct_ticks_reserve_only_actual_slots(portfolio):
    second = await portfolio.extra(new_asset=True)
    await portfolio.approve_all()
    await portfolio.configure(config(mission_slots=1, per_goal_slots=1))
    results = await asyncio.wait_for(asyncio.gather(portfolio.tick(), portfolio.tick()), timeout=20)
    assert sum(len(result.decision.selected_mission_ids) for result in results) == 1
    assert set(item.mission_id for result in results for item in result.decision.outcomes) == {
        portfolio.ledger.spec.id,
        second,
    }
    assert any(
        item.reason is R.SLOT_CAPACITY for result in results for item in result.decision.outcomes
    )


async def test_real_budget_capacity_preflight_and_counterfactual(portfolio):
    second = await portfolio.extra(new_asset=True)
    await portfolio.approve_all()
    await portfolio.configure(
        config(
            admission_floor=BudgetUnits(
                cost_microusd=60,
                requests=1,
                steps=1,
                seconds=2,
            )
        )
    )
    result = await portfolio.tick()
    decision = result.decision
    assert len(decision.selected_mission_ids) == 1
    assert {item.reason for item in decision.outcomes} == {R.SELECTED, R.BUDGET_CAPACITY}
    assert not decision.budget_reserved
    replay = replay_schedule(decision.snapshot)
    assert [(item.mission_id, item.action, item.reason) for item in replay] == [
        (item.mission_id, item.action, item.reason) for item in decision.outcomes
    ]
    assert all(item.lease_id is None for item in replay)
    denied = decision.outcomes[1].mission_id
    assert denied in (portfolio.ledger.spec.id, second)
    # An actual ledger hold changes the next tick's capacity. The previous
    # selection itself never consumed money or hard request units.
    await portfolio.reserve(
        decision.selected_mission_ids[0],
        BudgetUnits(
            cost_microusd=100,
            requests=1,
            steps=1,
            seconds=2,
        ),
    )
    next_result = await portfolio.tick()
    assert next_result.decision.outcomes[0].reason is R.BUDGET_CAPACITY
    assert not next_result.decision.selected_mission_ids


async def test_lease_claim_heartbeat_revocation_and_reconciliation(portfolio):
    await portfolio.approve_all()
    await portfolio.configure()
    result = await portfolio.tick()
    lease = await portfolio.lease(result.decision.outcomes[0].lease_id)
    assert lease.state is L.ALLOCATED
    assert not await portfolio.current(lease)
    claims = await asyncio.wait_for(
        asyncio.gather(portfolio.claim(lease), portfolio.claim(lease)), timeout=15
    )
    assert [item.newly_claimed for item in claims].count(True) == 1
    current = await portfolio.lease(lease.id)
    assert current.state is L.ACTIVE and await portfolio.current(current)
    renewed = await portfolio.run(
        heartbeat_resource_lease, actor=current.principal, lease_id=current.id, fence=current.fence
    )
    assert (
        renewed.row_version == current.row_version + 1 and renewed.expires_at >= current.expires_at
    )
    assert not await portfolio.run(
        resource_lease_current,
        actor=renewed.principal,
        mission_id=renewed.mission_id,
        lease_id=renewed.id,
        fence=renewed.fence + 1,
    )
    await portfolio.authority.control(ControlMode.REVOKE)
    assert not await portfolio.current(renewed)
    assert await portfolio.run(sweep_resource_leases, actor=portfolio.owner) == 1
    invalid = await portfolio.lease(lease.id)
    assert invalid.state is L.RECONCILIATION_REQUIRED
    assert not (await portfolio.claim(invalid)).newly_claimed
    with pytest.raises(PortfolioError):
        await portfolio.reconcile(invalid, StopObserver())
    await portfolio.cancel_mission(invalid.mission_id)
    with pytest.raises(PortfolioError):
        await portfolio.reconcile(invalid, StopObserver(stopped=False))
    with pytest.raises(PortfolioError):
        await portfolio.reconcile(invalid, StopObserver(match=False))
    released = await portfolio.reconcile(invalid, StopObserver())
    assert released.state is L.RELEASED
    assert not await portfolio.current(released)
    assert not (await portfolio.claim(released)).newly_claimed
    async with portfolio.ledger.sessions() as session:
        events = tuple(
            await session.scalars(
                select(ResourceLeaseEvent)
                .where(
                    ResourceLeaseEvent.tenant_id == portfolio.tenant,
                    ResourceLeaseEvent.lease_id == lease.id,
                )
                .order_by(ResourceLeaseEvent.sequence)
            )
        )
        assert [event.sequence for event in events] == list(range(1, released.row_version + 1))
        assert events[-1].event_type == "allocation.released"


async def test_expired_lease_retains_repo_until_real_reconciliation(portfolio):
    second = await portfolio.extra(new_goal=True)
    await portfolio.approve_all()
    await portfolio.configure(config(lease_seconds=5))
    first = await portfolio.tick()
    lease = await portfolio.lease(first.decision.outcomes[0].lease_id)
    await asyncio.sleep(5.2)
    # Claim after expiry marks reconciliation required; old lease is still
    # occupied. Even an unclaimed allocation requires a safe stop proof.
    denied = await portfolio.claim(lease)
    assert not denied.newly_claimed and denied.lease.state is L.RECONCILIATION_REQUIRED
    waiting = await portfolio.tick()
    assert waiting.decision.outcomes[0].reason is R.REPO_CONFLICT
    await portfolio.cancel_mission(lease.mission_id)
    with pytest.raises(PortfolioError):
        await portfolio.reconcile(denied.lease)
    released = await portfolio.reconcile(denied.lease, StopObserver())
    assert released.state is L.RELEASED
    follow = await portfolio.tick()
    assert follow.decision.selected_mission_ids == tuple(
        mission for mission in (portfolio.ledger.spec.id, second) if mission != lease.mission_id
    )


async def test_started_budget_prevents_release_even_with_stop_proof(portfolio):
    await portfolio.approve_all()
    await portfolio.configure()
    result = await portfolio.tick()
    lease = await portfolio.lease(result.decision.outcomes[0].lease_id)
    claim = await portfolio.claim(lease)
    assert claim.newly_claimed
    hold = await portfolio.reserve(lease.mission_id)
    claim_id = uuid4()
    assert (
        await portfolio.run(
            claim_budget,
            tenant_id=portfolio.tenant,
            reservation_id=hold.id,
            claim_id=claim_id,
            action_digest=hold.action_digest,
        )
    ).newly_started
    fenced = await portfolio.run(
        request_lease_reconciliation, actor=lease.principal, lease_id=lease.id, fence=lease.fence
    )
    await portfolio.cancel_mission(lease.mission_id)
    with pytest.raises(PortfolioError) as error:
        await portfolio.reconcile(fenced, StopObserver())
    assert error.value.code is PortfolioErrorCode.RECONCILIATION_REQUIRED
    await portfolio.run(
        settle_budget,
        tenant_id=portfolio.tenant,
        reservation_id=hold.id,
        claim_id=claim_id,
        settlement=BudgetSettlement(actual=FLOOR, cost_measured=True, evidence_digest=EVIDENCE),
    )
    assert (await portfolio.reconcile(fenced, StopObserver())).state is L.RELEASED


async def test_no_config_authority_denial_attention_dedup_and_acl(portfolio):
    await portfolio.approve_all()
    missing = await portfolio.tick()
    assert missing.decision.none_reason is R.CONFIG_UNAVAILABLE and not missing.decision.outcomes
    await portfolio.configure()
    await portfolio.authority.control(ControlMode.STOP)
    result = await portfolio.tick()
    assert result.decision.outcomes[0].reason is R.AUTHORITY_DENIED
    await portfolio.tick()
    queue = await portfolio.run(list_attention_queue, actor=portfolio.owner)
    assert len(queue) == 1 and queue[0].occurrences == 2
    assert not await portfolio.run(list_attention_queue, actor=portfolio.authority.reviewers[0])
    with pytest.raises(PortfolioError):
        await portfolio.run(
            schedule_portfolio, actor=portfolio.authority.reviewers[0], operation_id=uuid4()
        )
    with pytest.raises(PortfolioError):
        await portfolio.run(
            acknowledge_attention, actor=portfolio.authority.reviewers[0], item_id=queue[0].id
        )
    acknowledged = await portfolio.run(
        acknowledge_attention, actor=portfolio.owner, item_id=queue[0].id
    )
    assert acknowledged.resolved_at is not None
    assert not await portfolio.run(list_attention_queue, actor=portfolio.owner)
    await portfolio.tick()
    assert len(await portfolio.run(list_attention_queue, actor=portfolio.owner)) == 1


async def test_dependencies_prevent_admission_and_cycle_creation(portfolio):
    second = await portfolio.extra(new_asset=True)
    await portfolio.approve_all()
    await portfolio.configure()
    first = portfolio.ledger.spec.id
    await portfolio.priority(first, emergency=True, dependencies=(second,))
    with pytest.raises(PortfolioError) as error:
        await portfolio.priority(second, dependencies=(first,))
    assert error.value.code is PortfolioErrorCode.INVALID
    result = await portfolio.tick()
    assert result.decision.selected_mission_ids == (second,)
    assert (
        next(item for item in result.decision.outcomes if item.mission_id == first).reason
        is R.DEPENDENCY_UNMET
    )


async def test_atomic_outer_rollback_and_immutable_decision_history(portfolio):
    await portfolio.approve_all()
    await portfolio.configure()
    operation = uuid4()
    async with portfolio.ledger.sessions() as session:
        tx = await session.begin()
        result = await schedule_portfolio(session, actor=portfolio.owner, operation_id=operation)
        assert result.decision.selected_mission_ids
        await tx.rollback()
    assert (await portfolio.ledger.current()).state is S.APPROVED
    async with portfolio.ledger.sessions() as session:
        assert await session.get(DecisionRecord, result.decision.id) is None
        assert await session.get(ResourceLeaseRow, result.decision.outcomes[0].lease_id) is None
    committed = await portfolio.tick(operation)
    assert not committed.replayed
    stored = await portfolio.run(
        get_portfolio_decision, actor=portfolio.owner, decision_id=committed.decision.id
    )
    assert stored == committed.decision
    with pytest.raises(DBAPIError):
        async with portfolio.ledger.sessions() as session:
            async with session.begin():
                await session.execute(
                    text("UPDATE portfolio.decision_records SET digest=:digest WHERE id=:id"),
                    {"digest": EVIDENCE, "id": stored.id},
                )


async def test_budget_capacity_changed_before_claim_fences_allocation(portfolio):
    await portfolio.approve_all()
    await portfolio.configure()
    result = await portfolio.tick()
    lease = await portfolio.lease(result.decision.outcomes[0].lease_id)
    await portfolio.reserve(
        lease.mission_id, BudgetUnits(cost_microusd=100, requests=1, steps=1, seconds=2)
    )
    denied = await portfolio.claim(lease)
    assert not denied.newly_claimed and denied.lease.state is L.RECONCILIATION_REQUIRED


async def test_oversized_queue_rotates_past_blocked_oldest_candidate(portfolio, monkeypatch):
    monkeypatch.setattr("aeo_platform.portfolio._MAX_CANDIDATES", 1)
    second = await portfolio.extra(new_asset=True)
    await portfolio.approve_all()
    await portfolio.configure()
    first = portfolio.ledger.spec.id
    await portfolio.priority(first, dependencies=(second,))
    initial = await portfolio.tick()
    assert initial.decision.snapshot.queue_truncated
    assert initial.decision.outcomes[0].mission_id == first
    assert initial.decision.outcomes[0].reason is R.DEPENDENCY_UNMET
    next_tick = await portfolio.tick()
    assert next_tick.decision.snapshot.scan_after.mission_id == first
    assert next_tick.decision.selected_mission_ids == (second,)
