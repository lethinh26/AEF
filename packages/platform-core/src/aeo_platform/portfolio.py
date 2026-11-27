"""Tenant-serialized scheduler over real mission, authority and budget records.

Trusted operator/scheduler API; no model-originated authority, no external
execution. A lease reserves resource slots, not money or tool permissions.
"""

from datetime import timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Protocol
from uuid import UUID, uuid4

from aeo_contracts.budgets import (
    UNIT_FIELDS,
    BudgetUnits,
    ReservationRequest,
    ReservationStatus,
    utc_month_start,
)
from aeo_contracts.discovery import OpportunityAssessment
from aeo_contracts.goals import GoalSpec
from aeo_contracts.governance import (
    ActionKind,
    DecisionOutcome,
    EligibilityRequest,
    Principal,
    PrincipalType,
    WarrantStatus,
    contract_digest,
    digest_tool_arguments,
)
from aeo_contracts.missions import (
    TERMINAL_STATES,
    GateCheck,
    MissionOperation,
    MissionState,
    TransitionCommand,
    TrustedGateFacts,
)
from aeo_contracts.portfolio import (
    AccountCapacity,
    AttentionItem,
    LeaseClaim,
    LeaseState,
    OccupiedResource,
    PlanningSnapshot,
    PortfolioDecision,
    PrioritySpec,
    QueueCursor,
    ReconciliationContext,
    ReconciliationProof,
    RepoAccess,
    ResourceLease,
    ScheduleAction,
    ScheduleCandidate,
    SchedulerConfig,
    ScheduleReason,
    ScheduleResult,
)
from pydantic import ValidationError
from sqlalchemy import select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from aeo_platform.authority import (
    ADMIN_ROLES,
    AuthorityError,
    active_member_role,
    active_mission_warrant,
    build_snapshot,
    database_clock,
    effective_epoch,
    lock_authority,
    persist_decision,
    require_transaction,
)
from aeo_platform.authority_models import AuthorityPermit
from aeo_platform.budget_models import BudgetReservation
from aeo_platform.budgets import BudgetError, _reserve_accounts
from aeo_platform.goal_models import GoalVersion
from aeo_platform.governance import evaluate_eligibility
from aeo_platform.mission_models import Mission
from aeo_platform.missions import get_mission, transition_mission
from aeo_platform.models import AuditEvent, Goal, Opportunity, OutboxEvent
from aeo_platform.portfolio_models import (
    AttentionQueueRow,
    DecisionRecord,
    MissionPriorityVersion,
    ResourceLeaseEvent,
    ResourceLeaseRow,
    SchedulerConfigVersion,
)
from aeo_platform.portfolio_order import replay_schedule

S = MissionState
L = LeaseState
R = ScheduleReason
_MAX_CANDIDATES = 500
_ACTIVE_PHASES = {
    S.RESERVING,
    S.PLANNING,
    S.EXECUTING,
    S.VERIFYING,
    S.REPAIRING,
    S.READY_TO_DELIVER,
    S.WAITING_APPROVAL,
    S.DELIVERING,
}
_RELEASE_PHASES = TERMINAL_STATES | {S.BLOCKED, S.WAITING_INPUT, S.PENDING_OUTCOME}
_DEPENDENCY_SUCCESS = {S.PENDING_OUTCOME, S.COMPLETED_WITHOUT_OUTCOME, S.OUTCOME_VERIFIED}


class PortfolioErrorCode(StrEnum):
    DENIED = "portfolio_denied"
    NOT_FOUND = "portfolio_not_found"
    STALE = "portfolio_stale"
    CONFLICT = "portfolio_conflict"
    INVALID = "portfolio_invalid"
    UNAVAILABLE = "portfolio_unavailable"
    RECONCILIATION_REQUIRED = "portfolio_reconciliation_required"


class PortfolioError(ValueError):
    def __init__(self, code: PortfolioErrorCode):
        self.code = code
        super().__init__(code.value)


class ReconciliationResolver(Protocol):
    """Installed independent observer, never a model/API claim or arbitrary callback."""

    async def resolve(
        self,
        session: AsyncSession,
        *,
        actor: Principal,
        context: ReconciliationContext,
    ) -> ReconciliationProof | None: ...


class AllocationReadiness(Protocol):
    """Installed worker adapter may only narrow an already eligible candidate."""

    async def allows(self, session: AsyncSession, candidate: ScheduleCandidate) -> bool: ...


async def _human_role(session, actor: Principal):
    if actor.type is not PrincipalType.HUMAN_USER:
        return None
    return await active_member_role(session, actor.tenant_id, actor.id)


async def _admin(session, actor):
    if await _human_role(session, actor) not in ADMIN_ROLES:
        raise PortfolioError(PortfolioErrorCode.DENIED)


async def _current_config(session, tenant_id):
    row = await session.scalar(
        select(SchedulerConfigVersion)
        .where(
            SchedulerConfigVersion.tenant_id == tenant_id,
        )
        .order_by(SchedulerConfigVersion.version.desc())
        .limit(1)
    )
    if row is None:
        return None, None
    config = SchedulerConfig.model_validate(row.config)
    if contract_digest(config) != row.digest:
        raise PortfolioError(PortfolioErrorCode.UNAVAILABLE)
    return row.version, config


async def _scheduler_actor(session, actor, config):
    if (
        actor.type is PrincipalType.SERVICE_WORKER
        and config is not None
        and actor.id in config.scheduler_workers
    ):
        return
    await _admin(session, actor)


async def _audit(session, actor, action, resource_id, details, *, outcome="recorded"):
    session.add(
        AuditEvent(
            id=uuid4(),
            tenant_id=actor.tenant_id,
            actor=f"{actor.type.value}:{actor.id}",
            action=action,
            resource_type="portfolio",
            resource_id=str(resource_id),
            outcome=outcome,
            correlation_id=resource_id,
            details=details,
        )
    )
    await session.flush()


async def _outbox(
    session,
    actor,
    *,
    event_id,
    event_type,
    aggregate_type,
    aggregate_id,
    sequence,
    now,
    payload,
    previous=None,
    policy_decision_id=None,
):
    session.add(
        OutboxEvent(
            id=event_id,
            event_type=event_type,
            event_version=1,
            aggregate_type=aggregate_type,
            aggregate_id=aggregate_id,
            aggregate_version=sequence,
            tenant_id=actor.tenant_id,
            occurred_at=now,
            observed_at=now,
            actor=f"{actor.type.value}:{actor.id}",
            correlation_id=aggregate_id,
            causation_id=previous,
            policy_decision_id=policy_decision_id,
            payload=payload,
            payload_digest=digest_tool_arguments(payload),
        )
    )
    await session.flush()


def _view(row: ResourceLeaseRow) -> ResourceLease:
    return ResourceLease(
        id=row.id,
        tenant_id=row.tenant_id,
        mission_id=row.mission_id,
        goal_id=row.goal_id,
        asset_id=row.asset_id,
        decision_id=row.decision_id,
        principal=Principal(id=row.principal_id, tenant_id=row.tenant_id, type=row.principal_type),
        fence=row.fence,
        row_version=row.row_version,
        state=row.state,
        access=row.access,
        authority_epoch=row.authority_epoch,
        plan_version=row.plan_version,
        warrant_digest=row.warrant_digest,
        created_at=row.created_at,
        expires_at=row.expires_at,
        hard_deadline=row.hard_deadline,
        claimed_at=row.claimed_at,
        released_at=row.released_at,
    )


def _occupied(row):
    return OccupiedResource(
        mission_id=row.mission_id,
        goal_id=row.goal_id,
        asset_id=row.asset_id,
        opportunity_id=row.opportunity_id,
        access=row.access,
        emergency=row.emergency,
        sandbox=row.sandbox,
        ci=row.ci,
        state=row.state,
    )


async def _lease_event(
    session, actor, row, event_type, now, *, reason=None, policy_id=None, proof=None
):
    previous = await session.scalar(
        select(ResourceLeaseEvent.id).where(
            ResourceLeaseEvent.lease_id == row.id,
            ResourceLeaseEvent.sequence == row.row_version - 1,
        )
    )
    if row.row_version > 1 and previous is None:
        raise PortfolioError(PortfolioErrorCode.UNAVAILABLE)
    event_id = uuid4()
    payload = {
        "lease_id": str(row.id),
        "mission_id": str(row.mission_id),
        "decision_id": str(row.decision_id),
        "fence": row.fence,
        "state": row.state,
        "row_version": row.row_version,
        "reason": reason,
        "reconciliation_digest": row.reconciliation_digest,
    }
    if proof is not None:
        payload["reconciliation_proof"] = proof.model_dump(mode="json")
    session.add(
        ResourceLeaseEvent(
            id=event_id,
            tenant_id=row.tenant_id,
            lease_id=row.id,
            sequence=row.row_version,
            event_type=event_type,
            payload=payload,
            digest=digest_tool_arguments(payload),
            actor_id=actor.id,
            recorded_at=now,
        )
    )
    await _outbox(
        session,
        actor,
        event_id=event_id,
        event_type=event_type,
        aggregate_type="resource_lease",
        aggregate_id=row.id,
        sequence=row.row_version,
        now=now,
        payload=payload,
        previous=previous,
        policy_decision_id=policy_id,
    )
    await _audit(session, actor, event_type, row.id, payload)


async def _attention(
    session, actor, *, mission_id, owner_id, decision_id, reason, now, review_seconds
):
    row = await session.scalar(
        select(AttentionQueueRow)
        .where(
            AttentionQueueRow.tenant_id == actor.tenant_id,
            AttentionQueueRow.mission_id == mission_id,
            AttentionQueueRow.reason == reason,
            AttentionQueueRow.resolved_at.is_(None),
        )
        .with_for_update()
    )
    if row is None:
        row = AttentionQueueRow(
            id=uuid4(),
            tenant_id=actor.tenant_id,
            mission_id=mission_id,
            owner_id=owner_id,
            decision_id=decision_id,
            reason=reason,
            first_seen_at=now,
            last_seen_at=now,
            review_by=now + timedelta(seconds=review_seconds),
            occurrences=1,
        )
        session.add(row)
        await _audit(
            session,
            actor,
            "portfolio.attention.requested",
            row.id,
            {
                "mission_id": str(mission_id),
                "decision_id": str(decision_id),
                "reason": reason,
            },
        )
    else:
        row.owner_id = owner_id
        row.decision_id = decision_id
        row.last_seen_at = now
        row.occurrences += 1
        await session.flush()


async def _mark_reconciliation(session, actor, row, now, *, reason, review_seconds):
    if row.state not in {L.ALLOCATED, L.ACTIVE}:
        return
    row.state = L.RECONCILIATION_REQUIRED.value
    row.row_version += 1
    # The authority gateway cannot replay a pre-existing permit after loss of
    # resource ownership. Budget holds remain for verified recovery/settlement.
    await session.execute(
        update(AuthorityPermit)
        .where(
            AuthorityPermit.tenant_id == row.tenant_id,
            AuthorityPermit.mission_id == row.mission_id,
            AuthorityPermit.state == "issued",
        )
        .values(state="revoked")
    )
    await session.execute(
        update(AuthorityPermit)
        .where(
            AuthorityPermit.tenant_id == row.tenant_id,
            AuthorityPermit.mission_id == row.mission_id,
            AuthorityPermit.state == "claimed",
        )
        .values(state="cancel_requested")
    )
    await _lease_event(
        session, actor, row, "allocation.reconciliation_required", now, reason=reason
    )
    owner_id = await session.scalar(
        select(Goal.owner_id).where(Goal.tenant_id == row.tenant_id, Goal.id == row.goal_id)
    )
    if owner_id is None:
        raise PortfolioError(PortfolioErrorCode.UNAVAILABLE)
    await _attention(
        session,
        actor,
        mission_id=row.mission_id,
        owner_id=owner_id,
        decision_id=row.decision_id,
        reason=R.LEASE_RECONCILIATION,
        now=now,
        review_seconds=review_seconds,
    )


async def publish_scheduler_config(
    session: AsyncSession,
    *,
    actor: Principal,
    config: SchedulerConfig,
    expected_version: int,
) -> int:
    require_transaction(session)
    config = SchedulerConfig.model_validate(config.model_dump(mode="python"))
    if type(expected_version) is not int or expected_version < 0:
        raise PortfolioError(PortfolioErrorCode.INVALID)
    async with session.begin_nested():
        await lock_authority(session, actor.tenant_id, tenant_optional=True)
        await _admin(session, actor)
        previous, _ = await _current_config(session, actor.tenant_id)
        if (previous or 0) != expected_version:
            raise PortfolioError(PortfolioErrorCode.STALE)
        now = await database_clock(session)
        version = expected_version + 1
        session.add(
            SchedulerConfigVersion(
                tenant_id=actor.tenant_id,
                version=version,
                config=config.model_dump(mode="json"),
                digest=contract_digest(config),
                actor_id=actor.id,
                created_at=now,
            )
        )
        await session.flush()
        # Config changes fence old allocations rather than silently extending a
        # grant or violating a lowered slot cap. They remain occupied.
        rows = tuple(
            await session.scalars(
                select(ResourceLeaseRow)
                .where(
                    ResourceLeaseRow.tenant_id == actor.tenant_id,
                    ResourceLeaseRow.state.in_((L.ALLOCATED, L.ACTIVE)),
                )
                .order_by(ResourceLeaseRow.fence)
                .with_for_update()
            )
        )
        for row in rows:
            await _mark_reconciliation(
                session,
                actor,
                row,
                now,
                reason="scheduler_config_changed",
                review_seconds=config.review_seconds,
            )
        await _audit(
            session,
            actor,
            "portfolio.config.published",
            actor.tenant_id,
            {
                "config_version": version,
                "config_digest": contract_digest(config),
            },
        )
        return version


async def _current_priorities(session, tenant_id):
    rows = await session.scalars(
        select(MissionPriorityVersion)
        .where(MissionPriorityVersion.tenant_id == tenant_id)
        .distinct(MissionPriorityVersion.mission_id)
        .order_by(
            MissionPriorityVersion.mission_id,
            MissionPriorityVersion.version.desc(),
        )
    )
    result = {}
    for row in rows:
        priority = PrioritySpec.model_validate(row.priority)
        if contract_digest(priority) != row.digest:
            raise PortfolioError(PortfolioErrorCode.UNAVAILABLE)
        result[row.mission_id] = (row.version, priority)
    return result


async def publish_mission_priority(
    session: AsyncSession,
    *,
    actor: Principal,
    mission_id: UUID,
    priority: PrioritySpec,
    expected_version: int,
) -> int:
    require_transaction(session)
    priority = PrioritySpec.model_validate(priority.model_dump(mode="python"))
    if (
        type(expected_version) is not int
        or expected_version < 0
        or mission_id in priority.dependencies
    ):
        raise PortfolioError(PortfolioErrorCode.INVALID)
    async with session.begin_nested():
        await lock_authority(session, actor.tenant_id, tenant_optional=True)
        await _admin(session, actor)
        mission = await get_mission(session, tenant_id=actor.tenant_id, mission_id=mission_id)
        if mission is None:
            raise PortfolioError(PortfolioErrorCode.NOT_FOUND)
        if mission.state not in {S.PROPOSED, S.ELIGIBILITY_CHECK, S.APPROVED}:
            raise PortfolioError(PortfolioErrorCode.CONFLICT)
        priorities = await _current_priorities(session, actor.tenant_id)
        if priorities.get(mission_id, (0, None))[0] != expected_version:
            raise PortfolioError(PortfolioErrorCode.STALE)
        if priority.dependencies:
            actual = set(
                await session.scalars(
                    select(Mission.id).where(
                        Mission.tenant_id == actor.tenant_id, Mission.id.in_(priority.dependencies)
                    )
                )
            )
            if actual != set(priority.dependencies):
                raise PortfolioError(PortfolioErrorCode.NOT_FOUND)
        # Check the existing persisted graph + proposed changes without
        # recursion or trusting a caller's claimed DAG validation.
        pending = list(priority.dependencies)
        visited = set()
        while pending:
            dependency = pending.pop()
            if dependency == mission_id:
                raise PortfolioError(PortfolioErrorCode.INVALID)
            if dependency in visited:
                continue
            visited.add(dependency)
            if dependency in priorities:
                pending.extend(priorities[dependency][1].dependencies)
        now = await database_clock(session)
        version = expected_version + 1
        session.add(
            MissionPriorityVersion(
                tenant_id=actor.tenant_id,
                mission_id=mission_id,
                version=version,
                priority=priority.model_dump(mode="json"),
                digest=contract_digest(priority),
                actor_id=actor.id,
                created_at=now,
            )
        )
        await _audit(
            session,
            actor,
            "portfolio.priority.published",
            mission_id,
            {
                "priority_version": version,
                "priority_digest": contract_digest(priority),
            },
        )
        return version


async def _authority_decision(session, actor, mission, warrant, global_row, local, *, now):
    # Actor is the subject of the actual warrant, not the scheduler's
    # authenticated operator. Audit separately attributes the scheduler mutation.
    snapshot = None
    if local is not None and warrant is not None and warrant.status is WarrantStatus.ACTIVE:
        snapshot = await build_snapshot(
            session,
            actor=actor,
            warrant=warrant,
            global_row=global_row,
            local=local,
            now=now,
            active_warrant=True,
        )
    if warrant is None:
        warrant = mission.warrant
    if warrant is None:
        return None
    return evaluate_eligibility(
        EligibilityRequest(
            principal=actor,
            proposed_warrant=warrant.model_copy(
                update={
                    "status": WarrantStatus.PROPOSED,
                }
            ),
        ),
        snapshot,
        now=now,
    )


async def _budget_capacities(session, mission, config, now):
    spec = mission.spec
    request = ReservationRequest(
        tenant_id=spec.tenant_id,
        goal_id=spec.goal_id,
        goal_version=spec.goal_version,
        mission_id=spec.id,
        operation_id=uuid4(),
        action_digest=contract_digest(spec),
        amount=config.admission_floor,
        lease_seconds=config.lease_seconds,
    )
    try:
        accounts = await _reserve_accounts(session, request, utc_month_start(now))
    except BudgetError:
        return None
    charter = await session.get(GoalVersion, (spec.goal_id, spec.goal_version))
    if charter is None or charter.tenant_id != spec.tenant_id:
        return None
    goal = GoalSpec.model_validate(charter.spec)
    limits = spec.resources
    if (
        any(account.blocked for account in accounts)
        or Decimal(accounts[1].limit_cost_microusd)
        > Decimal(str(goal.spending.usd_per_month)) * 1_000_000
        or Decimal(accounts[2].limit_cost_microusd)
        > Decimal(str(goal.spending.usd_per_mission)) * 1_000_000
        or accounts[2].limit_cost_microusd > limits.max_cost_microusd
        or accounts[2].limit_requests > limits.max_model_requests
        or accounts[2].limit_steps > limits.max_steps
        or accounts[2].limit_seconds > limits.max_elapsed_seconds
    ):
        return None
    # Integer balance snapshot under the same locks as budget reservation. No
    # balance update and no ledger reservation exists from this check.
    return tuple(
        AccountCapacity(
            account_id=account.id,
            remaining=BudgetUnits(
                **{
                    unit: getattr(account, f"limit_{unit}")
                    - getattr(account, f"reserved_{unit}")
                    - getattr(account, f"spent_{unit}")
                    for unit in UNIT_FIELDS
                }
            ),
        )
        for account in accounts
    )


async def _candidate(session, row, global_row, local, config, priorities, now):
    mission, warrant = await active_mission_warrant(session, row.tenant_id, row.id)
    if mission is None or mission.warrant is None or mission.state is not S.APPROVED:
        raise PortfolioError(PortfolioErrorCode.UNAVAILABLE)
    pinned = mission.warrant
    policy = await _authority_decision(
        session,
        pinned.principal,
        mission,
        warrant,
        global_row,
        local,
        now=now,
    )
    if policy is not None:
        await persist_decision(session, policy)
    reason = None
    if policy is None or policy.outcome is DecisionOutcome.DENY:
        reason = R.AUTHORITY_DENIED
    elif policy.outcome is not DecisionOutcome.ALLOW:
        reason = R.EVIDENCE_REQUIRED
    elif pinned.expires_at <= now + timedelta(seconds=config.admission_floor.seconds):
        reason = R.AUTHORITY_DENIED
    # Historical released leases cannot be reused by reverting a mission row.
    if await session.scalar(
        select(ResourceLeaseRow.id).where(
            ResourceLeaseRow.tenant_id == row.tenant_id,
            ResourceLeaseRow.mission_id == row.id,
        )
    ):
        reason = reason or R.LEASE_ALREADY_EXISTS
    opportunity_version = None
    opportunity_digest = None
    access = (
        RepoAccess.WRITE if set(pinned.scope.actions) - {ActionKind.READ_CODE} else RepoAccess.READ
    )
    if row.opportunity_id is not None:
        opportunity = await session.scalar(
            select(Opportunity)
            .where(
                Opportunity.tenant_id == row.tenant_id,
                Opportunity.id == row.opportunity_id,
            )
            .with_for_update(read=True)
        )
        if opportunity is None:
            reason = reason or R.OPPORTUNITY_STALE
        else:
            opportunity_version = opportunity.row_version
            opportunity_digest = digest_tool_arguments(
                {
                    "id": str(opportunity.id),
                    "version": opportunity.row_version,
                    "status": opportunity.status,
                    "assessment": opportunity.assessment,
                }
            )
            try:
                assessment = OpportunityAssessment.model_validate(opportunity.assessment)
            except ValidationError:
                reason = reason or R.OPPORTUNITY_STALE
            else:
                if (
                    opportunity.status not in {"proposed", "accepted"}
                    or (opportunity.goal_id is not None and opportunity.goal_id != row.goal_id)
                    or row.asset_id not in assessment.asset_scope
                    or (assessment.goal_ids and row.goal_id not in assessment.goal_ids)
                    or assessment.expiry <= now
                ):
                    reason = reason or R.OPPORTUNITY_STALE
                elif (
                    access is RepoAccess.WRITE and assessment.candidate_action == "GATHER_EVIDENCE"
                ):
                    # Discovery currently certifies investigation only. Human
                    # owner must provide separate validated evidence/replan.
                    reason = reason or R.EVIDENCE_REQUIRED
    priority_version, priority = priorities.get(row.id, (0, PrioritySpec()))
    unresolved = ()
    if priority.dependencies:
        satisfied = set(
            await session.scalars(
                select(Mission.id).where(
                    Mission.tenant_id == row.tenant_id,
                    Mission.id.in_(priority.dependencies),
                    Mission.state.in_(_DEPENDENCY_SUCCESS),
                )
            )
        )
        unresolved = tuple(sorted(set(priority.dependencies) - satisfied))
    capacities = ()
    if reason is None:
        current = await _budget_capacities(session, mission, config, now)
        if current is None:
            reason = R.BUDGET_UNAVAILABLE
        else:
            capacities = current
    owner_id = await session.scalar(
        select(Goal.owner_id).where(Goal.tenant_id == row.tenant_id, Goal.id == row.goal_id)
    )
    if owner_id is None:
        raise PortfolioError(PortfolioErrorCode.UNAVAILABLE)
    return ScheduleCandidate(
        mission_id=row.id,
        goal_id=row.goal_id,
        goal_version=row.goal_version,
        asset_id=row.asset_id,
        opportunity_id=row.opportunity_id,
        opportunity_version=opportunity_version,
        opportunity_digest=opportunity_digest,
        owner_id=owner_id,
        mission_row_version=mission.row_version,
        plan_version=mission.current_plan_version,
        warrant_version=pinned.version,
        policy_version=pinned.policy_version,
        authority_epoch=policy.authority_epoch if policy is not None else None,
        policy_decision_id=policy.decision_id if policy is not None else None,
        spec_digest=contract_digest(mission.spec),
        warrant_digest=contract_digest(pinned),
        queued_at=row.updated_at,
        access=access,
        sandbox=True,
        ci=ActionKind.RUN_TESTS in pinned.scope.actions,
        risk=pinned.scope.max_risk,
        priority_version=priority_version,
        priority=priority,
        unresolved_dependencies=unresolved,
        capacities=capacities,
        preflight_block=reason,
    )


class _ReservationGate:
    """Only APPROVED->RESERVING. Never assert BUDGET_RESERVED or execution facts."""

    def __init__(self, actor, row, policy, warrant):
        self.actor, self.row, self.policy, self.warrant = actor, row, policy, warrant

    async def resolve(self, session, *, context, mission, command):
        now = await database_clock(session)
        if (
            context.operation is not MissionOperation.TRANSITION
            or context.actor != self.actor
            or context.mission_id != self.row.mission_id
            or context.current_state is not S.APPROVED
            or context.target_state is not S.RESERVING
            or mission is None
            or mission.warrant != self.warrant
            or self.policy.outcome is not DecisionOutcome.ALLOW
            or not now < self.policy.expires_at
            or not now < self.row.expires_at
        ):
            return None
        return TrustedGateFacts(
            gate_id=uuid4(),
            context_digest=context.digest,
            observed_at=now,
            expires_at=min(
                self.policy.expires_at, self.row.expires_at, now + timedelta(seconds=20)
            ),
            checks=(GateCheck.ACTOR_AUTHORIZED, GateCheck.CURRENT_AUTHORITY),
            evidence_digest=contract_digest(_view(self.row)),
            policy_decision_id=self.policy.decision_id,
            warrant=self.warrant,
        )


async def _allocate(
    session, actor, candidate, decision_id, config_version, config, global_row, local
):
    # Re-resolve live authority just before committing a lease and state edge.
    mission, warrant = await active_mission_warrant(session, actor.tenant_id, candidate.mission_id)
    if (
        mission is None
        or warrant is None
        or mission.state is not S.APPROVED
        or mission.row_version != candidate.mission_row_version
        or contract_digest(warrant) != candidate.warrant_digest
        or local is None
        or candidate.authority_epoch != effective_epoch(global_row, local)
    ):
        raise PortfolioError(PortfolioErrorCode.STALE)
    now = await database_clock(session)
    policy = await _authority_decision(
        session, warrant.principal, mission, warrant, global_row, local, now=now
    )
    if policy is None or policy.outcome is not DecisionOutcome.ALLOW or policy.expires_at is None:
        raise PortfolioError(PortfolioErrorCode.STALE)
    capacities = await _budget_capacities(session, mission, config, now)
    if (
        capacities is None
        or {item.account_id for item in capacities}
        != {item.account_id for item in candidate.capacities}
        or any(
            getattr(item.remaining, unit) < getattr(config.admission_floor, unit)
            for item in capacities
            for unit in UNIT_FIELDS
        )
    ):
        raise PortfolioError(PortfolioErrorCode.STALE)
    await persist_decision(session, policy)
    checked_at = await database_clock(session)
    if utc_month_start(checked_at) != utc_month_start(now) or checked_at >= policy.expires_at:
        raise PortfolioError(PortfolioErrorCode.STALE)
    now = checked_at
    hard_deadline = min(
        warrant.expires_at, now + timedelta(seconds=mission.spec.resources.max_elapsed_seconds)
    )
    expires_at = min(hard_deadline, now + timedelta(seconds=config.lease_seconds))
    if expires_at <= now:
        raise PortfolioError(PortfolioErrorCode.STALE)
    row = ResourceLeaseRow(
        id=uuid4(),
        tenant_id=actor.tenant_id,
        mission_id=candidate.mission_id,
        goal_id=candidate.goal_id,
        asset_id=candidate.asset_id,
        opportunity_id=candidate.opportunity_id,
        decision_id=decision_id,
        config_version=config_version,
        principal_id=warrant.principal.id,
        principal_type=warrant.principal.type.value,
        row_version=1,
        state=L.ALLOCATED.value,
        access=candidate.access.value,
        emergency=candidate.priority.emergency,
        sandbox=candidate.sandbox,
        ci=candidate.ci,
        authority_epoch=policy.authority_epoch,
        plan_version=candidate.plan_version,
        warrant_digest=candidate.warrant_digest,
        created_at=now,
        expires_at=expires_at,
        hard_deadline=hard_deadline,
    )
    session.add(row)
    await session.flush()
    changed = await transition_mission(
        session,
        actor=actor,
        mission_id=candidate.mission_id,
        command=TransitionCommand(
            operation_id=uuid4(), expected_row_version=mission.row_version, target=S.RESERVING
        ),
        resolver=_ReservationGate(actor, row, policy, warrant),
    )
    await _lease_event(
        session, actor, row, "allocation.reserved", now, policy_id=policy.decision_id
    )
    return row.id, changed.event_id


def _decision(row):
    value = PortfolioDecision.model_validate(row.decision)
    if (
        value.id != row.id
        or value.tenant_id != row.tenant_id
        or value.operation_id != row.operation_id
        or value.supersedes != row.supersedes
        or contract_digest(value) != row.digest
        or (value.snapshot is not None and contract_digest(value.snapshot) != value.input_digest)
    ):
        raise PortfolioError(PortfolioErrorCode.UNAVAILABLE)
    return value


async def schedule_portfolio(
    session: AsyncSession,
    *,
    actor: Principal,
    operation_id: UUID,
    readiness: AllocationReadiness | None = None,
) -> ScheduleResult:
    """Greedy admission, allocation and APPROVED->RESERVING in one transaction.

    Only existing approved missions are candidates. No LLM-supplied ranking,
    capacity, eligibility or approval. No budget reservation at this stage.
    """
    require_transaction(session)
    async with session.begin_nested():
        global_row, local = await lock_authority(session, actor.tenant_id, tenant_optional=True)
        config_version, config = await _current_config(session, actor.tenant_id)
        await _scheduler_actor(session, actor, config)
        if readiness is not None and actor.type is not PrincipalType.SERVICE_WORKER:
            raise PortfolioError(PortfolioErrorCode.DENIED)
        existing = await session.scalar(
            select(DecisionRecord).where(
                DecisionRecord.tenant_id == actor.tenant_id,
                DecisionRecord.operation_id == operation_id,
            )
        )
        if existing is not None:
            decision = _decision(existing)
            if decision.actor != actor:
                raise PortfolioError(PortfolioErrorCode.CONFLICT)
            return ScheduleResult(decision=decision, replayed=True)
        previous_row = await session.scalar(
            select(DecisionRecord)
            .where(
                DecisionRecord.tenant_id == actor.tenant_id,
            )
            .order_by(DecisionRecord.decided_at.desc(), DecisionRecord.id)
            .limit(1)
        )
        previous = previous_row.id if previous_row is not None else None
        now = await database_clock(session)
        snapshot = None
        outcomes = ()
        decision_id = uuid4()
        none_reason = R.CONFIG_UNAVAILABLE
        if config is not None:
            await _sweep_locked(session, actor, global_row, local, config_version, config, now)
            occupied = tuple(
                _occupied(row)
                for row in await session.scalars(
                    select(ResourceLeaseRow)
                    .where(
                        ResourceLeaseRow.tenant_id == actor.tenant_id,
                        ResourceLeaseRow.state != L.RELEASED,
                    )
                    .order_by(ResourceLeaseRow.fence)
                )
            )
            queue = (
                select(Mission)
                .where(
                    Mission.tenant_id == actor.tenant_id,
                    Mission.state == S.APPROVED,
                )
                .order_by(Mission.updated_at, Mission.id)
            )
            rows = tuple(await session.scalars(queue.limit(_MAX_CANDIDATES + 1)))
            truncated = len(rows) > _MAX_CANDIDATES
            scan_after = None
            # Rotate bounded scan windows only for an oversized queue; oldest
            # blocked candidates cannot permanently hide all later work.
            if truncated and previous_row is not None:
                prior_snapshot = _decision(previous_row).snapshot
                if (
                    prior_snapshot is not None
                    and prior_snapshot.queue_truncated
                    and prior_snapshot.candidates
                ):
                    last = prior_snapshot.candidates[-1]
                    scan_after = QueueCursor(queued_at=last.queued_at, mission_id=last.mission_id)
                    cursor = (scan_after.queued_at, scan_after.mission_id)
                    key = tuple_(Mission.updated_at, Mission.id)
                    later = tuple(
                        await session.scalars(queue.where(key > cursor).limit(_MAX_CANDIDATES))
                    )
                    earlier = tuple(
                        await session.scalars(
                            queue.where(key <= cursor).limit(_MAX_CANDIDATES - len(later))
                        )
                    )
                    rows = later + earlier
            priorities = await _current_priorities(session, actor.tenant_id)
            candidates = tuple(
                [
                    await _candidate(session, row, global_row, local, config, priorities, now)
                    for row in rows[:_MAX_CANDIDATES]
                ]
            )
            if readiness is not None:
                # The installed worker may not grant authority, inject capacity
                # or replace the ranking. Record unsupported candidates in the
                # same immutable snapshot so the decision remains replayable.
                candidates = tuple(
                    [
                        candidate.model_copy(
                            update={
                                "preflight_block": R.CONFIG_UNAVAILABLE,
                                "capacities": (),
                            }
                        )
                        if candidate.preflight_block is None
                        and not await readiness.allows(session, candidate)
                        else candidate
                        for candidate in candidates
                    ]
                )
            snapshot = PlanningSnapshot(
                tenant_id=actor.tenant_id,
                observed_at=now,
                config_version=config_version,
                config=config,
                occupied=occupied,
                candidates=candidates,
                queue_truncated=truncated,
                scan_after=scan_after,
            )
            by_id = {candidate.mission_id: candidate for candidate in candidates}
            committed = []
            for item in replay_schedule(snapshot):
                candidate = by_id[item.mission_id]
                if item.action is ScheduleAction.ALLOCATE:
                    lease_id, event_id = await _allocate(
                        session,
                        actor,
                        candidate,
                        decision_id,
                        config_version,
                        config,
                        global_row,
                        local,
                    )
                    item = item.model_copy(
                        update={"lease_id": lease_id, "mission_event_id": event_id}
                    )
                elif item.action in {ScheduleAction.ESCALATE, ScheduleAction.GATHER_EVIDENCE} or (
                    item.queue_age_seconds >= config.starvation_seconds
                ):
                    await _attention(
                        session,
                        actor,
                        mission_id=candidate.mission_id,
                        owner_id=candidate.owner_id,
                        decision_id=decision_id,
                        reason=item.reason
                        if item.action in {ScheduleAction.ESCALATE, ScheduleAction.GATHER_EVIDENCE}
                        else R.STARVATION,
                        now=now,
                        review_seconds=config.review_seconds,
                    )
                committed.append(item)
            outcomes = tuple(committed)
            none_reason = (
                R.QUEUE_LIMIT
                if truncated
                else (outcomes[0].reason if outcomes else R.NO_CANDIDATES)
            )
        selected = tuple(
            item.mission_id for item in outcomes if item.action is ScheduleAction.ALLOCATE
        )
        decided_at = await database_clock(session)
        decision = PortfolioDecision(
            id=decision_id,
            tenant_id=actor.tenant_id,
            operation_id=operation_id,
            actor=actor,
            decided_at=decided_at,
            review_after=decided_at + timedelta(seconds=config.review_seconds if config else 900),
            snapshot=snapshot,
            input_digest=contract_digest(snapshot)
            if snapshot is not None
            else digest_tool_arguments(
                {
                    "tenant_id": str(actor.tenant_id),
                    "config": None,
                }
            ),
            supersedes=previous,
            outcomes=outcomes,
            selected_mission_ids=selected,
            none_reason=None if selected else none_reason,
        )
        session.add(
            DecisionRecord(
                id=decision_id,
                tenant_id=actor.tenant_id,
                operation_id=operation_id,
                config_version=config_version,
                supersedes=previous,
                decision=decision.model_dump(mode="json"),
                digest=contract_digest(decision),
                decided_at=decided_at,
            )
        )
        await session.flush()
        payload = {
            "decision_id": str(decision_id),
            "decision_digest": contract_digest(decision),
            "input_digest": decision.input_digest,
            "selected_mission_ids": [str(item) for item in selected],
            "none_reason": decision.none_reason.value if decision.none_reason else None,
            "candidates": len(outcomes),
            "budget_reserved": False,
        }
        await _outbox(
            session,
            actor,
            event_id=decision_id,
            event_type="decision.committed" if previous is None else "decision.reconsidered",
            aggregate_type="portfolio_decision",
            aggregate_id=decision_id,
            sequence=1,
            now=decided_at,
            payload=payload,
            previous=previous,
        )
        await _audit(session, actor, "portfolio.decision.committed", decision_id, payload)
        return ScheduleResult(decision=decision, replayed=False)


async def _find_lease(session, tenant_id, lease_id, fence=None):
    row = await session.scalar(
        select(ResourceLeaseRow)
        .where(
            ResourceLeaseRow.tenant_id == tenant_id,
            ResourceLeaseRow.id == lease_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None or (fence is not None and (type(fence) is not int or fence != row.fence)):
        raise PortfolioError(PortfolioErrorCode.NOT_FOUND)
    return row


def _runtime_matches(actor, row):
    return (
        actor.tenant_id == row.tenant_id
        and actor.id == row.principal_id
        and actor.type == row.principal_type
    )


async def _lease_valid(
    session, row, global_row, local, config_version, config, *, now, initial=False
):
    if (
        local is None
        or config is None
        or config_version != row.config_version
        or now >= row.expires_at
        or now >= row.hard_deadline
        or effective_epoch(global_row, local) != row.authority_epoch
    ):
        return False
    mission, warrant = await active_mission_warrant(session, row.tenant_id, row.mission_id)
    if (
        mission is None
        or warrant is None
        or mission.state not in ({S.RESERVING} if initial else _ACTIVE_PHASES)
        or warrant.principal != _view(row).principal
        or contract_digest(warrant) != row.warrant_digest
        or mission.current_plan_version != row.plan_version
    ):
        return False
    record = await session.get(DecisionRecord, row.decision_id)
    if record is None or record.tenant_id != row.tenant_id:
        return False
    frozen = _decision(record).snapshot
    candidate = (
        next((item for item in frozen.candidates if item.mission_id == row.mission_id), None)
        if frozen
        else None
    )
    if (
        candidate is None
        or candidate.warrant_digest != row.warrant_digest
        or candidate.spec_digest != contract_digest(mission.spec)
        or candidate.opportunity_id != mission.spec.opportunity_id
    ):
        return False
    if candidate.opportunity_id is not None:
        opportunity = await session.scalar(
            select(Opportunity)
            .where(
                Opportunity.tenant_id == row.tenant_id,
                Opportunity.id == candidate.opportunity_id,
            )
            .with_for_update(read=True)
        )
        if (
            opportunity is None
            or opportunity.row_version != candidate.opportunity_version
            or opportunity.status not in {"proposed", "accepted"}
            or digest_tool_arguments(
                {
                    "id": str(opportunity.id),
                    "version": opportunity.row_version,
                    "status": opportunity.status,
                    "assessment": opportunity.assessment,
                }
            )
            != candidate.opportunity_digest
            or OpportunityAssessment.model_validate(opportunity.assessment).expiry <= now
        ):
            return False
    if candidate.priority.dependencies:
        satisfied = set(
            await session.scalars(
                select(Mission.id).where(
                    Mission.tenant_id == row.tenant_id,
                    Mission.id.in_(candidate.priority.dependencies),
                    Mission.state.in_(_DEPENDENCY_SUCCESS),
                )
            )
        )
        if satisfied != set(candidate.priority.dependencies):
            return False
    decision = await _authority_decision(
        session,
        warrant.principal,
        mission,
        warrant,
        global_row,
        local,
        now=now,
    )
    if (
        decision is None
        or decision.outcome is not DecisionOutcome.ALLOW
        or decision.expires_at is None
    ):
        return False
    capacities = await _budget_capacities(session, mission, config, now)
    if capacities is None or (
        initial
        and any(
            getattr(item.remaining, unit) < getattr(config.admission_floor, unit)
            for item in capacities
            for unit in UNIT_FIELDS
        )
    ):
        return False
    checked_at = await database_clock(session)
    return utc_month_start(checked_at) == utc_month_start(now) and checked_at < min(
        row.expires_at, row.hard_deadline, decision.expires_at
    )


async def get_resource_lease(
    session: AsyncSession, *, actor: Principal, lease_id: UUID
) -> ResourceLease:
    """Authenticated runtime owner or tenant scheduler/admin read; not a grant."""
    await lock_authority(session, actor.tenant_id, tenant_optional=True)
    _, config = await _current_config(session, actor.tenant_id)
    row = await _find_lease(session, actor.tenant_id, lease_id)
    if not _runtime_matches(actor, row):
        await _scheduler_actor(session, actor, config)
    return _view(row)


async def resource_lease_current(
    session: AsyncSession,
    *,
    actor: Principal,
    mission_id: UUID,
    lease_id: UUID,
    fence: int,
) -> bool:
    """Live read-only PEP fence check in the same tenant-first transaction."""
    try:
        global_row, local = await lock_authority(session, actor.tenant_id, tenant_optional=True)
        config_version, config = await _current_config(session, actor.tenant_id)
        row = await _find_lease(session, actor.tenant_id, lease_id, fence)
        if (
            config is None
            or row.mission_id != mission_id
            or not _runtime_matches(actor, row)
            or row.state != L.ACTIVE
        ):
            return False
        now = await database_clock(session)
        return await _lease_valid(session, row, global_row, local, config_version, config, now=now)
    except (PortfolioError, AuthorityError, ValidationError):
        return False


async def claim_resource_lease(
    session: AsyncSession,
    *,
    actor: Principal,
    lease_id: UUID,
    fence: int,
) -> LeaseClaim:
    """One-time runtime ownership claim; never replay a successful start."""
    require_transaction(session)
    async with session.begin_nested():
        global_row, local = await lock_authority(session, actor.tenant_id, tenant_optional=True)
        config_version, config = await _current_config(session, actor.tenant_id)
        row = await _find_lease(session, actor.tenant_id, lease_id, fence)
        if not _runtime_matches(actor, row):
            raise PortfolioError(PortfolioErrorCode.DENIED)
        if row.state != L.ALLOCATED:
            return LeaseClaim(newly_claimed=False, lease=_view(row))
        now = await database_clock(session)
        valid = config is not None and await _lease_valid(
            session,
            row,
            global_row,
            local,
            config_version,
            config,
            now=now,
            initial=True,
        )
        now = await database_clock(session)
        valid = valid and now < row.expires_at and now < row.hard_deadline
        if not valid:
            await _mark_reconciliation(
                session,
                actor,
                row,
                now,
                reason="claim_fence_invalid",
                review_seconds=config.review_seconds if config else 900,
            )
            return LeaseClaim(newly_claimed=False, lease=_view(row))
        # Claiming a slot is not claiming a budget reservation or starting
        # execution. A new tool still needs actual policy and ledger claims.
        row.state = L.ACTIVE.value
        row.claimed_at = now
        row.expires_at = min(row.hard_deadline, now + timedelta(seconds=config.lease_seconds))
        row.row_version += 1
        await _lease_event(session, actor, row, "allocation.claimed", now)
        return LeaseClaim(newly_claimed=True, lease=_view(row))


async def heartbeat_resource_lease(
    session: AsyncSession,
    *,
    actor: Principal,
    lease_id: UUID,
    fence: int,
) -> ResourceLease:
    """Renew only current active ownership; expiry cannot be resurrected."""
    require_transaction(session)
    async with session.begin_nested():
        global_row, local = await lock_authority(session, actor.tenant_id, tenant_optional=True)
        config_version, config = await _current_config(session, actor.tenant_id)
        row = await _find_lease(session, actor.tenant_id, lease_id, fence)
        if not _runtime_matches(actor, row):
            raise PortfolioError(PortfolioErrorCode.DENIED)
        if row.state != L.ACTIVE:
            return _view(row)
        now = await database_clock(session)
        valid = config is not None and await _lease_valid(
            session,
            row,
            global_row,
            local,
            config_version,
            config,
            now=now,
        )
        now = await database_clock(session)
        valid = valid and now < row.expires_at and now < row.hard_deadline
        if not valid:
            await _mark_reconciliation(
                session,
                actor,
                row,
                now,
                reason="heartbeat_fence_invalid",
                review_seconds=config.review_seconds if config else 900,
            )
        else:
            row.expires_at = min(row.hard_deadline, now + timedelta(seconds=config.lease_seconds))
            row.row_version += 1
            await _lease_event(session, actor, row, "allocation.heartbeat", now)
        return _view(row)


async def _sweep_locked(session, actor, global_row, local, config_version, config, now):
    rows = tuple(
        await session.scalars(
            select(ResourceLeaseRow)
            .where(
                ResourceLeaseRow.tenant_id == actor.tenant_id,
                ResourceLeaseRow.state.in_((L.ALLOCATED, L.ACTIVE)),
            )
            .order_by(ResourceLeaseRow.fence)
            .with_for_update()
        )
    )
    count = 0
    for row in rows:
        # Sweep checks real authority even if TTL hasn't elapsed (revocation,
        # phase changes, policy change). Every marked lease still occupies.
        now = await database_clock(session)
        if not await _lease_valid(
            session,
            row,
            global_row,
            local,
            config_version,
            config,
            now=now,
            initial=row.state == L.ALLOCATED,
        ):
            await _mark_reconciliation(
                session,
                actor,
                row,
                now,
                reason="sweep_fence_invalid",
                review_seconds=config.review_seconds if config else 900,
            )
            count += 1
    return count


async def sweep_resource_leases(session: AsyncSession, *, actor: Principal) -> int:
    require_transaction(session)
    async with session.begin_nested():
        global_row, local = await lock_authority(session, actor.tenant_id, tenant_optional=True)
        version, config = await _current_config(session, actor.tenant_id)
        await _scheduler_actor(session, actor, config)
        return await _sweep_locked(
            session, actor, global_row, local, version, config, await database_clock(session)
        )


async def request_lease_reconciliation(
    session: AsyncSession, *, actor: Principal, lease_id: UUID, fence: int
) -> ResourceLease:
    """Scheduler or current runtime may relinquish start authority, not capacity."""
    require_transaction(session)
    async with session.begin_nested():
        await lock_authority(session, actor.tenant_id, tenant_optional=True)
        _, config = await _current_config(session, actor.tenant_id)
        row = await _find_lease(session, actor.tenant_id, lease_id, fence)
        if not _runtime_matches(actor, row):
            await _scheduler_actor(session, actor, config)
        await _mark_reconciliation(
            session,
            actor,
            row,
            await database_clock(session),
            reason="requested_safe_stop",
            review_seconds=config.review_seconds if config else 900,
        )
        return _view(row)


async def reconcile_resource_lease(
    session: AsyncSession,
    *,
    actor: Principal,
    lease_id: UUID,
    fence: int,
    expected_row_version: int,
    resolver: ReconciliationResolver | None = None,
) -> ResourceLease:
    """Release only after independently observed shutdown and settled DB effects."""
    require_transaction(session)
    async with session.begin_nested():
        await lock_authority(session, actor.tenant_id, tenant_optional=True)
        _, config = await _current_config(session, actor.tenant_id)
        await _scheduler_actor(session, actor, config)
        row = await _find_lease(session, actor.tenant_id, lease_id, fence)
        # Never allow a runtime principal to certify its own stop.
        if _runtime_matches(actor, row):
            raise PortfolioError(PortfolioErrorCode.DENIED)
        if row.state == L.RELEASED:
            return _view(row)
        if type(expected_row_version) is not int or row.row_version != expected_row_version:
            raise PortfolioError(PortfolioErrorCode.STALE)
        if row.state != L.RECONCILIATION_REQUIRED or resolver is None:
            raise PortfolioError(PortfolioErrorCode.RECONCILIATION_REQUIRED)
        mission = await get_mission(session, tenant_id=row.tenant_id, mission_id=row.mission_id)
        if (
            mission is None
            or mission.state not in _RELEASE_PHASES
            or (
                mission.checkpoint is not None and mission.checkpoint.checkpoint.has_unknown_effects
            )
        ):
            raise PortfolioError(PortfolioErrorCode.RECONCILIATION_REQUIRED)
        context = ReconciliationContext(
            lease=_view(row),
            mission_row_version=mission.row_version,
            checkpoint_digest=mission.checkpoint.digest if mission.checkpoint else None,
        )
        proof = await resolver.resolve(session, actor=actor, context=context)
        if not isinstance(proof, ReconciliationProof):
            raise PortfolioError(PortfolioErrorCode.RECONCILIATION_REQUIRED)
        proof = ReconciliationProof.model_validate(proof.model_dump(mode="python"))
        now = await database_clock(session)
        if (
            proof.context_digest != context.digest
            or not proof.observed_at <= now < proof.expires_at
            or proof.expires_at - proof.observed_at > timedelta(seconds=30)
            or not all(
                (
                    proof.worker_stopped,
                    proof.sandbox_stopped,
                    proof.credentials_revoked,
                    proof.external_effects_reconciled,
                )
            )
        ):
            raise PortfolioError(PortfolioErrorCode.RECONCILIATION_REQUIRED)
        # Actual DB effects/holds must be settled or safely released by their
        # respective services, not erased by reconciliation proof.
        pending_budget = await session.scalar(
            select(BudgetReservation.id)
            .where(
                BudgetReservation.tenant_id == row.tenant_id,
                BudgetReservation.mission_id == row.mission_id,
                BudgetReservation.status.in_(
                    (ReservationStatus.RESERVED, ReservationStatus.STARTED)
                ),
            )
            .limit(1)
        )
        pending_permit = await session.scalar(
            select(AuthorityPermit.id)
            .where(
                AuthorityPermit.tenant_id == row.tenant_id,
                AuthorityPermit.mission_id == row.mission_id,
                AuthorityPermit.state.in_(("issued", "claimed", "cancel_requested")),
            )
            .limit(1)
        )
        if pending_budget is not None or pending_permit is not None:
            raise PortfolioError(PortfolioErrorCode.RECONCILIATION_REQUIRED)
        now = await database_clock(session)
        if now >= proof.expires_at:
            raise PortfolioError(PortfolioErrorCode.RECONCILIATION_REQUIRED)
        row.state = L.RELEASED.value
        row.released_at = now
        row.reconciliation_digest = contract_digest(proof)
        row.row_version += 1
        await _lease_event(session, actor, row, "allocation.released", now, proof=proof)
        return _view(row)


def _attention_view(row):
    return AttentionItem(
        id=row.id,
        tenant_id=row.tenant_id,
        mission_id=row.mission_id,
        owner_id=row.owner_id,
        reason=row.reason,
        decision_id=row.decision_id,
        first_seen_at=row.first_seen_at,
        last_seen_at=row.last_seen_at,
        review_by=row.review_by,
        occurrences=row.occurrences,
        resolved_at=row.resolved_at,
    )


async def list_attention_queue(session: AsyncSession, *, actor: Principal, limit: int = 100):
    """Human admin or actual active goal owner; no agent or cross-tenant access."""
    if type(limit) is not int or not 1 <= limit <= 200:
        raise PortfolioError(PortfolioErrorCode.INVALID)
    await lock_authority(session, actor.tenant_id, tenant_optional=True)
    role = await _human_role(session, actor)
    if role is None:
        raise PortfolioError(PortfolioErrorCode.DENIED)
    statement = (
        select(AttentionQueueRow)
        .join(
            Mission,
            (Mission.id == AttentionQueueRow.mission_id)
            & (Mission.tenant_id == AttentionQueueRow.tenant_id),
        )
        .join(Goal, (Goal.id == Mission.goal_id) & (Goal.tenant_id == Mission.tenant_id))
        .where(
            AttentionQueueRow.tenant_id == actor.tenant_id,
            AttentionQueueRow.resolved_at.is_(None),
        )
    )
    if role not in ADMIN_ROLES:
        statement = statement.where(Goal.owner_id == actor.id)
    rows = await session.scalars(
        statement.order_by(AttentionQueueRow.review_by, AttentionQueueRow.id).limit(limit)
    )
    return tuple(_attention_view(row) for row in rows)


async def acknowledge_attention(
    session: AsyncSession,
    *,
    actor: Principal,
    item_id: UUID,
) -> AttentionItem:
    """Acknowledge a review item; never grant a lease or release a resource."""
    require_transaction(session)
    async with session.begin_nested():
        await lock_authority(session, actor.tenant_id, tenant_optional=True)
        role = await _human_role(session, actor)
        if role is None:
            raise PortfolioError(PortfolioErrorCode.DENIED)
        row = await session.scalar(
            select(AttentionQueueRow)
            .where(
                AttentionQueueRow.tenant_id == actor.tenant_id,
                AttentionQueueRow.id == item_id,
            )
            .with_for_update()
        )
        if row is None:
            raise PortfolioError(PortfolioErrorCode.NOT_FOUND)
        mission = await get_mission(session, tenant_id=actor.tenant_id, mission_id=row.mission_id)
        owner = (
            await session.scalar(
                select(Goal.owner_id).where(
                    Goal.tenant_id == actor.tenant_id,
                    Goal.id == mission.spec.goal_id,
                )
            )
            if mission
            else None
        )
        if role not in ADMIN_ROLES and owner != actor.id:
            raise PortfolioError(PortfolioErrorCode.DENIED)
        if row.resolved_at is None:
            row.resolved_at = await database_clock(session)
            row.resolved_by = actor.id
            await _audit(
                session,
                actor,
                "portfolio.attention.acknowledged",
                row.id,
                {
                    "mission_id": str(row.mission_id),
                    "decision_id": str(row.decision_id),
                    "reason": row.reason,
                },
            )
        return _attention_view(row)


async def get_portfolio_decision(
    session: AsyncSession, *, actor: Principal, decision_id: UUID
) -> PortfolioDecision:
    """Whole portfolio includes competing tenants' internal project data only
    within this tenant; restrict full decision records to tenant admins/scheduler."""
    await lock_authority(session, actor.tenant_id, tenant_optional=True)
    _, config = await _current_config(session, actor.tenant_id)
    await _scheduler_actor(session, actor, config)
    row = await session.scalar(
        select(DecisionRecord).where(
            DecisionRecord.tenant_id == actor.tenant_id,
            DecisionRecord.id == decision_id,
        )
    )
    if row is None:
        raise PortfolioError(PortfolioErrorCode.NOT_FOUND)
    return _decision(row)
