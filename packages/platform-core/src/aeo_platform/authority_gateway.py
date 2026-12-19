"""PostgreSQL implementation of the existing atomic gateway store protocol.

This module issues/claims durable permits, not tools. A gateway constructed
without an authenticated principal or trusted runtime resolver fails closed.
"""

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Protocol
from uuid import UUID

from aeo_contracts.authority import RuntimeFacts
from aeo_contracts.budgets import (
    UNIT_FIELDS,
    BudgetSettlement,
    ReservationRequest,
    ReservationStatus,
    utc_month_start,
)
from aeo_contracts.goals import GoalSpec
from aeo_contracts.governance import (
    DRAFT_ACTIONS,
    ActionFacts,
    ActionKind,
    ActionPermit,
    ActionRequest,
    ActionState,
    DecisionOutcome,
    EligibilityRequest,
    ExecutionOutcome,
    PermitClaimDenial,
    PolicyDecision,
    PolicyPhase,
    Principal,
    WarrantStatus,
    contract_digest,
)
from aeo_contracts.missions import DeliveryKind, MissionState
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aeo_platform.authority import (
    AuthorityError,
    AuthorityErrorCode,
    _audit,
    active_mission_warrant,
    approval_record,
    approval_rows,
    build_snapshot,
    current_policy,
    database_clock,
    effective_epoch,
    lock_authority,
    persist_decision,
)
from aeo_platform.authority_models import AuthorityDecision, AuthorityPermit
from aeo_platform.budgets import (
    BudgetError,
    _reserve_accounts,
    _validate_available,
    claim_budget,
    get_budget_reservation,
    reserve_budget,
    settle_budget,
)
from aeo_platform.goal_models import GoalVersion
from aeo_platform.governance import GatewayAuthorizer, evaluate_action, evaluate_eligibility

APPROVAL_WINDOW = timedelta(minutes=5)


class RuntimeFactsResolver(Protocol):
    """Installed PEP adapter: resolve actual args/path/lease/attestation.

    The resolver owns the actual immutable tool arguments and sandbox identity.
    Never implement this by parsing a model's self-attested boolean fields.
    It must be read-only, local/bounded and recheck live facts at each phase.
    """

    async def resolve(
        self,
        session: AsyncSession,
        *,
        request: ActionRequest,
        phase: str,
    ) -> RuntimeFacts | None: ...


class ExecutionFence(Protocol):
    async def current(self, session: AsyncSession) -> bool: ...


@dataclass(frozen=True)
class _Resolved:
    state: ActionState
    reservation: ReservationRequest
    mission_state: MissionState


async def load_runtime_snapshot(
    session: AsyncSession,
    *,
    actor: Principal,
    mission_id: UUID,
):
    """Reusable current DB authority for provider/runtime adapters.

    An ALLOW here is advisory and does not reserve quota or mint a permit.
    Call in a tenant-first transaction. Exact provider/data/budget/lease
    constraints still belong to the provider/runtime admission adapter.
    """
    global_row, local = await lock_authority(session, actor.tenant_id)
    mission, warrant = await active_mission_warrant(session, actor.tenant_id, mission_id)
    if mission is None or warrant is None or warrant.principal != actor:
        return None
    if mission.state not in {
        MissionState.EXECUTING,
        MissionState.REPAIRING,
        MissionState.DELIVERING,
    }:
        return None
    now = await database_clock(session)
    snapshot = await build_snapshot(
        session,
        actor=actor,
        warrant=warrant,
        global_row=global_row,
        local=local,
        now=now,
        active_warrant=True,
    )
    decision = evaluate_eligibility(
        EligibilityRequest(
            principal=actor,
            proposed_warrant=warrant.model_copy(update={"status": WarrantStatus.PROPOSED}),
        ),
        snapshot,
        now=now,
    )
    if decision.outcome is not DecisionOutcome.ALLOW:
        return None
    return mission, snapshot


class PostgresAuthorizationStore:
    """One trusted logical operation per store instance.

    operation_id is allocated by the runtime before evaluating actual args.
    It is permanent across retries. No re-mint after any permit is issued,
    claimed, revoked or settled for that operation.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        authenticated_principal: Principal,
        operation_id: UUID,
        runtime_facts_resolver: RuntimeFactsResolver | None,
        execution_fence: ExecutionFence | None = None,
    ):
        self._sessions = session_factory
        self._principal = authenticated_principal
        self._operation_id = operation_id
        self._resolver = runtime_facts_resolver
        self._execution_fence = execution_fence

    def _matches_actor(self, request: ActionRequest) -> bool:
        return request.principal == self._principal

    async def _existing_permit(self, session):
        return await session.scalar(
            select(AuthorityPermit)
            .where(
                AuthorityPermit.tenant_id == self._principal.tenant_id,
                AuthorityPermit.operation_id == self._operation_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    async def _resolve(
        self,
        session: AsyncSession,
        request: ActionRequest,
        phase: str,
        *,
        permit_row: AuthorityPermit | None = None,
    ) -> _Resolved | None:
        if not self._matches_actor(request) or self._resolver is None:
            return None
        tenant = self._principal.tenant_id
        global_row, local = await lock_authority(session, tenant, tenant_optional=True)
        if local is None:
            return None
        if self._execution_fence is not None and not await self._execution_fence.current(session):
            return None
        current_permit = await self._existing_permit(session)
        if permit_row is None and current_permit is not None:
            return None
        if permit_row is not None and (
            current_permit is None or current_permit.id != permit_row.id
        ):
            return None
        earlier = await session.scalar(
            select(AuthorityDecision)
            .where(
                AuthorityDecision.tenant_id == tenant,
                AuthorityDecision.operation_id == self._operation_id,
            )
            .order_by(AuthorityDecision.evaluated_at, AuthorityDecision.id)
            .limit(1)
        )
        if earlier is not None and earlier.decision["action_digest"] != contract_digest(request):
            return None
        mission, warrant = await active_mission_warrant(session, tenant, request.mission_id)
        if mission is None or warrant is None or warrant.principal != self._principal:
            return None
        if request.target.kind in DRAFT_ACTIONS:
            if (
                mission.spec.delivery is not DeliveryKind.PULL_REQUEST
                or mission.state
                not in {
                    MissionState.READY_TO_DELIVER,
                    MissionState.WAITING_APPROVAL,
                    MissionState.DELIVERING,
                }
                or request.target.artifact_digest != mission.verified_artifact_digest
            ):
                return None
        elif mission.state is not MissionState.EXECUTING:
            return None
        now = await database_clock(session)
        snapshot = await build_snapshot(
            session,
            actor=self._principal,
            warrant=warrant,
            global_row=global_row,
            local=local,
            now=now,
            active_warrant=True,
        )
        if snapshot is None:
            return None
        raw = await self._resolver.resolve(session, request=request, phase=phase)
        now = await database_clock(session)
        if raw is None or not isinstance(raw, RuntimeFacts):
            return None
        facts = RuntimeFacts.model_validate(raw.model_dump(mode="python"))
        if (
            facts.request_digest != contract_digest(request)
            or facts.args_digest != request.target.args_digest
            or not facts.observed_at <= now < facts.expires_at
            or facts.expires_at - facts.observed_at > timedelta(seconds=30)
        ):
            return None
        snapshot = snapshot.model_copy(
            update={
                "valid_until": min(snapshot.valid_until, facts.expires_at),
            }
        )
        budget_request = ReservationRequest(
            tenant_id=tenant,
            goal_id=warrant.goal_id,
            goal_version=warrant.goal_version,
            mission_id=warrant.id,
            operation_id=self._operation_id,
            action_digest=contract_digest(request),
            amount=facts.reservation,
            lease_seconds=30,
        )
        available = await self._budget_available(
            session,
            mission,
            budget_request,
            now,
            permit_row=permit_row,
        )
        policy = await current_policy(session, local)
        asset = (
            next(item for item in policy.assets if item.asset_id == request.target.asset_id)
            if any(item.asset_id == request.target.asset_id for item in policy.assets)
            else None
        )
        if asset is None:
            return None
        action_facts = ActionFacts(
            request_digest=facts.request_digest,
            risk=facts.risk,
            tool_args_validated=facts.tool_args_validated,
            canonical_paths_verified=facts.canonical_paths_verified,
            sandbox_attested=facts.sandbox_attested,
            data_policy_allowed=facts.data_policy_allowed,
            budget_available=available,
            lease_available=facts.lease_available,
            rate_available=facts.rate_available,
            evidence_ready=facts.evidence_ready,
            required_approvals=asset.approval_count
            if (
                request.target.kind in asset.approval_actions
                or request.target.kind is ActionKind.PUBLISH_DRAFT
            )
            else 0,
        )
        state = ActionState(snapshot=snapshot, facts=action_facts)
        initial = evaluate_action(request, state, now=now)
        if initial.binding is not None:
            rows = await approval_rows(
                session, tenant, self._operation_id, contract_digest(initial.binding)
            )
            if any(row.status == "rejected" for row in rows):
                return None
            approvals = tuple(
                approval_record(
                    row, initial.binding, claimed_permit_id=permit_row.id if permit_row else None
                )
                for row in rows
                if row.status == "approved"
                and (
                    row.consumed_by is None
                    if permit_row is None
                    else row.consumed_by == permit_row.id
                )
            )
            state = state.model_copy(update={"approvals": approvals})
        return _Resolved(state, budget_request, mission.state)

    async def _budget_available(self, session, mission, request, now, *, permit_row):
        try:
            accounts = await _reserve_accounts(session, request, utc_month_start(now))
            version = await session.get(GoalVersion, (request.goal_id, request.goal_version))
            if version is None or version.tenant_id != request.tenant_id:
                return False
            goal = GoalSpec.model_validate(version.spec)
            limits = mission.spec.resources
            if (
                Decimal(accounts[1].limit_cost_microusd)
                > Decimal(str(goal.spending.usd_per_month)) * 1_000_000
                or Decimal(accounts[2].limit_cost_microusd)
                > Decimal(str(goal.spending.usd_per_mission)) * 1_000_000
                or accounts[2].limit_cost_microusd > limits.max_cost_microusd
                or accounts[2].limit_requests > limits.max_model_requests
                or accounts[2].limit_steps > limits.max_steps
                or accounts[2].limit_seconds > limits.max_elapsed_seconds
                or any(account.blocked for account in accounts)
                or (
                    mission.started_at is not None
                    and now + timedelta(seconds=request.amount.seconds)
                    > mission.started_at + timedelta(seconds=limits.max_elapsed_seconds)
                )
            ):
                return False
            if permit_row is None:
                _validate_available(accounts, request.amount)
            else:
                # Claim against the already-held quota, not spare capacity.
                hold = await get_budget_reservation(
                    session,
                    tenant_id=request.tenant_id,
                    reservation_id=permit_row.budget_reservation_id,
                )
                if (
                    hold is None
                    or hold.status is not ReservationStatus.RESERVED
                    or hold.operation_id != request.operation_id
                    or hold.mission_id != request.mission_id
                    or hold.goal_id != request.goal_id
                    or hold.goal_version != request.goal_version
                    or hold.action_digest != request.action_digest
                    or now >= hold.expires_at
                    or any(
                        getattr(request.amount, unit) > getattr(hold.amount, unit)
                        for unit in UNIT_FIELDS
                    )
                ):
                    return False
            return True
        except BudgetError:
            return False

    async def load_action_state(self, request: ActionRequest) -> ActionState | None:
        if not self._matches_actor(request):
            return None
        async with self._sessions() as session:
            async with session.begin():
                resolved = await self._resolve(session, request, "evaluate")
                return resolved.state if resolved else None

    @staticmethod
    def _equivalent(decision, live):
        return (
            decision.outcome == live.outcome
            and decision.reason_code == live.reason_code
            and decision.binding == live.binding
            and decision.policy_version == live.policy_version
            and decision.authority_epoch == live.authority_epoch
            and decision.approval_ids == live.approval_ids
        )

    async def commit_authorization(
        self,
        request: ActionRequest,
        state: ActionState | None,
        decision: PolicyDecision,
        permit: ActionPermit | None,
    ) -> bool:
        # Never let an untrusted request write audit under another tenant.
        if (
            not self._matches_actor(request)
            or decision.principal != self._principal
            or decision.phase is not PolicyPhase.ACTION
            or decision.tenant_id != self._principal.tenant_id
            or decision.action_digest != contract_digest(request)
            or decision.mission_id != request.mission_id
            or decision.goal_id != request.goal_id
            or decision.asset_id != request.target.asset_id
            or decision.action_kind != request.target.kind
        ):
            return False
        async with self._sessions() as session:
            async with session.begin():
                if decision.outcome is DecisionOutcome.DENY:
                    if permit is not None:
                        return False
                    await lock_authority(session, self._principal.tenant_id, tenant_optional=True)
                    await persist_decision(session, decision, operation_id=self._operation_id)
                    return True
                try:
                    async with session.begin_nested():
                        resolved = await self._resolve(session, request, "authorize")
                        if resolved is None:
                            return False
                        now = await database_clock(session)
                        live = evaluate_action(request, resolved.state, now=now)
                        if not self._equivalent(decision, live):
                            return False
                        if decision.outcome is not DecisionOutcome.ALLOW:
                            if permit is not None:
                                return False
                            deadline = None
                            if decision.outcome is DecisionOutcome.REQUIRE_APPROVAL:
                                warrant = resolved.state.snapshot.warrant
                                deadline = min(now + APPROVAL_WINDOW, warrant.expires_at)
                                earlier_deadline = await session.scalar(
                                    select(AuthorityDecision.approval_deadline)
                                    .where(
                                        AuthorityDecision.tenant_id == decision.tenant_id,
                                        AuthorityDecision.operation_id == self._operation_id,
                                        AuthorityDecision.binding_digest
                                        == contract_digest(decision.binding),
                                        AuthorityDecision.approval_deadline.is_not(None),
                                    )
                                    .order_by(AuthorityDecision.approval_deadline)
                                    .limit(1)
                                )
                                if earlier_deadline is not None:
                                    deadline = min(deadline, earlier_deadline)
                            await persist_decision(
                                session,
                                decision,
                                operation_id=self._operation_id,
                                approval_deadline=deadline,
                            )
                            return True
                        if (
                            permit is None
                            or permit.decision_id != decision.decision_id
                            or permit.binding != decision.binding
                            or permit.expires_at != decision.expires_at
                            or permit.issued_at != decision.evaluated_at
                            or not GatewayAuthorizer._matches_request(request, permit)
                            or not now < permit.expires_at <= live.expires_at
                            or (
                                request.target.kind in DRAFT_ACTIONS
                                and resolved.mission_state is not MissionState.DELIVERING
                            )
                        ):
                            return False
                        hold = await reserve_budget(session, resolved.reservation)
                        if (
                            hold.status is not ReservationStatus.RESERVED
                            or hold.expires_at < permit.expires_at
                        ):
                            # Roll back any new hold rather than committing a
                            # partially granted authorization at rollover.
                            raise AuthorityError(AuthorityErrorCode.STALE)
                        now = await database_clock(session)
                        if now >= permit.expires_at:
                            raise AuthorityError(AuthorityErrorCode.STALE)
                        rows = await approval_rows(
                            session,
                            decision.tenant_id,
                            self._operation_id,
                            contract_digest(permit.binding),
                        )
                        selected = [row for row in rows if row.id in decision.approval_ids]
                        if len(selected) != len(decision.approval_ids) or any(
                            row.status != "approved"
                            or row.consumed_at is not None
                            or not row.decided_at <= now < row.expires_at
                            for row in selected
                        ):
                            raise AuthorityError(AuthorityErrorCode.STALE)
                        for row in selected:
                            row.consumed_at = now
                            row.consumed_by = permit.permit_id
                        await persist_decision(session, decision, operation_id=self._operation_id)
                        session.add(
                            AuthorityPermit(
                                id=permit.permit_id,
                                tenant_id=decision.tenant_id,
                                mission_id=request.mission_id,
                                decision_id=decision.decision_id,
                                operation_id=self._operation_id,
                                budget_reservation_id=hold.id,
                                permit=permit.model_dump(mode="json"),
                                digest=contract_digest(permit),
                                authority_epoch=permit.binding.authority_epoch,
                                state="issued",
                                issued_at=permit.issued_at,
                                expires_at=permit.expires_at,
                            )
                        )
                        await session.flush()
                        return True
                except (AuthorityError, BudgetError):
                    return False

    async def claim_for_execution(self, request: ActionRequest, permit: ActionPermit) -> bool:
        if not self._matches_actor(request) or not GatewayAuthorizer._matches_request(
            request, permit
        ):
            return False
        async with self._sessions() as session:
            async with session.begin():
                try:
                    async with session.begin_nested():
                        global_row, local = await lock_authority(session, self._principal.tenant_id)
                        row = await self._existing_permit(session)
                        now = await database_clock(session)
                        if (
                            row is None
                            or row.id != permit.permit_id
                            or row.state != "issued"
                            or row.digest != contract_digest(permit)
                            or ActionPermit.model_validate(row.permit) != permit
                            or row.authority_epoch != effective_epoch(global_row, local)
                            or not permit.issued_at <= now < permit.expires_at
                        ):
                            return False
                        resolved = await self._resolve(session, request, "claim", permit_row=row)
                        if resolved is None:
                            return False
                        now = await database_clock(session)
                        live = evaluate_action(request, resolved.state, now=now)
                        original_row = await session.get(AuthorityDecision, row.decision_id)
                        if original_row is None:
                            return False
                        original = PolicyDecision.model_validate(original_row.decision)
                        if (
                            live.outcome is not DecisionOutcome.ALLOW
                            or live.binding != permit.binding
                            or live.approval_ids != original.approval_ids
                            or now >= permit.expires_at
                            or (
                                request.target.kind in DRAFT_ACTIONS
                                and resolved.mission_state is not MissionState.DELIVERING
                            )
                        ):
                            return False
                        claim = await claim_budget(
                            session,
                            tenant_id=row.tenant_id,
                            reservation_id=row.budget_reservation_id,
                            claim_id=row.id,
                            action_digest=contract_digest(request),
                        )
                        now = await database_clock(session)
                        if not claim.newly_started or now >= permit.expires_at:
                            raise AuthorityError(AuthorityErrorCode.STALE)
                        row.state = "claimed"
                        row.claimed_at = now
                        await _audit(
                            session,
                            self._principal,
                            "governance.action.intent",
                            row.id,
                            {
                                "decision_id": str(row.decision_id),
                                "operation_id": str(row.operation_id),
                                "mission_id": str(row.mission_id),
                                "request_digest": permit.binding.request_digest,
                                "binding_digest": contract_digest(permit.binding),
                                "budget_reservation_id": str(row.budget_reservation_id),
                            },
                        )
                        await session.flush()
                        return True
                except (AuthorityError, BudgetError):
                    return False

    async def append_claim_denial(self, denial: PermitClaimDenial) -> None:
        if denial.principal != self._principal:
            return
        async with self._sessions() as session:
            async with session.begin():
                await lock_authority(session, self._principal.tenant_id, tenant_optional=True)
                await _audit(
                    session,
                    self._principal,
                    "governance.action.claim_denied",
                    denial.event_id,
                    denial.model_dump(mode="json"),
                    outcome="denied",
                )

    async def execution_current(self, permit: ActionPermit) -> bool:
        """Poll from a running PEP; false means stop/reconcile, never retry."""
        if (
            permit.binding.tenant_id != self._principal.tenant_id
            or permit.binding.principal_id != self._principal.id
        ):
            return False
        try:
            async with self._sessions() as session:
                async with session.begin():
                    global_row, local = await lock_authority(session, self._principal.tenant_id)
                    row = await self._existing_permit(session)
                    if not (
                        row is not None
                        and row.id == permit.permit_id
                        and row.state == "claimed"
                        and row.digest == contract_digest(permit)
                        and row.authority_epoch == effective_epoch(global_row, local)
                    ):
                        return False
                    now = await database_clock(session)
                    mission, warrant = await active_mission_warrant(
                        session, row.tenant_id, row.mission_id
                    )
                    hold = await get_budget_reservation(
                        session, tenant_id=row.tenant_id, reservation_id=row.budget_reservation_id
                    )
                    # The permit TTL limits admission, while the reserved
                    # execution time and warrant expiry bound an in-flight call.
                    current = (
                        mission is not None
                        and warrant is not None
                        and warrant.principal == self._principal
                        and warrant.valid_from <= now < warrant.expires_at
                        and mission.state
                        == (
                            MissionState.DELIVERING
                            if permit.binding.action_kind in DRAFT_ACTIONS
                            else MissionState.EXECUTING
                        )
                        and (
                            permit.binding.action_kind not in DRAFT_ACTIONS
                            or mission.spec.delivery is DeliveryKind.PULL_REQUEST
                        )
                        and hold is not None
                        and hold.status is ReservationStatus.STARTED
                        and hold.claim_id == row.id
                        and hold.started_at is not None
                        and now < hold.started_at + timedelta(seconds=hold.amount.seconds)
                        and (
                            mission.started_at is None
                            or now
                            < mission.started_at
                            + timedelta(seconds=mission.spec.resources.max_elapsed_seconds)
                        )
                    )
                    if current and self._execution_fence is not None:
                        current = await self._execution_fence.current(session)
                    if not current:
                        row.state = "cancel_requested"
                        await _audit(
                            session,
                            self._principal,
                            "governance.action.cancel_requested",
                            row.id,
                            {
                                "decision_id": str(row.decision_id),
                                "reason": "execution_fence_expired",
                            },
                        )
                    return current
        except Exception:
            return False

    async def record_outcome(
        self,
        permit: ActionPermit,
        *,
        outcome: ExecutionOutcome,
        settlement: BudgetSettlement | None = None,
        result_digest: str | None = None,
    ) -> bool:
        """Trusted result/reconciliation service; do not expose to the model.

        Unknown effects retain their full reservation until verified settlement.
        A revocation cannot undo an already-started side effect.
        """
        if (
            permit.binding.tenant_id != self._principal.tenant_id
            or permit.binding.principal_id != self._principal.id
            or not isinstance(outcome, ExecutionOutcome)
            or (
                result_digest is not None
                and (
                    len(result_digest) != 71
                    or not result_digest.startswith("sha256:")
                    or any(c not in "0123456789abcdef" for c in result_digest[7:])
                )
            )
        ):
            return False
        terminal = outcome in {ExecutionOutcome.SUCCEEDED, ExecutionOutcome.FAILED}
        if terminal != (settlement is not None) or (terminal and result_digest is None):
            return False
        async with self._sessions() as session:
            async with session.begin():
                await lock_authority(session, self._principal.tenant_id, tenant_optional=True)
                row = await self._existing_permit(session)
                if (
                    row is None
                    or row.id != permit.permit_id
                    or row.digest != contract_digest(permit)
                ):
                    return False
                if row.state == "settled":
                    if not terminal or row.outcome != outcome or row.result_digest != result_digest:
                        return False
                    hold = await get_budget_reservation(
                        session, tenant_id=row.tenant_id, reservation_id=row.budget_reservation_id
                    )
                    return hold is not None and hold.settlement == settlement
                if row.state not in {"claimed", "cancel_requested"}:
                    return False
                previous = row.state
                if terminal:
                    hold = await settle_budget(
                        session,
                        tenant_id=row.tenant_id,
                        reservation_id=row.budget_reservation_id,
                        claim_id=row.id,
                        settlement=settlement,
                    )
                    settled_at = await database_clock(session)
                    row.state = "settled"
                    row.settled_at = settled_at
                    accounting_status = hold.status.value
                else:
                    row.state = "cancel_requested"
                    accounting_status = "held"
                row.outcome = outcome.value
                row.result_digest = result_digest
                await _audit(
                    session,
                    self._principal,
                    "governance.action.outcome",
                    row.id,
                    {
                        "decision_id": str(row.decision_id),
                        "mission_id": str(row.mission_id),
                        "previous_state": previous,
                        "outcome": outcome.value,
                        "result_digest": result_digest,
                        "accounting_status": accounting_status,
                    },
                )
                return True
