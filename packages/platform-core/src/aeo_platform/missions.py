"""Durable mission state service. The caller owns the surrounding transaction.

Only authenticated, internal service adapters may call these operations. A
request is a proposed mutation, never trusted evidence or an execution grant.
"""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Protocol
from uuid import UUID, uuid4

from aeo_contracts.goals import GoalSpec
from aeo_contracts.governance import (
    FrozenContract,
    Principal,
    PrincipalType,
    Warrant,
    contract_digest,
    digest_tool_arguments,
)
from aeo_contracts.missions import (
    CheckpointCommand,
    CheckpointView,
    CreateMissionCommand,
    GateCheck,
    GateContext,
    MissionCheckpointSpec,
    MissionEventView,
    MissionMutationResult,
    MissionOperation,
    MissionReason,
    MissionSpec,
    MissionState,
    MissionVersionView,
    MissionView,
    PermissionMode,
    ReviseMissionCommand,
    TransitionCommand,
    TrustedGateFacts,
)
from aeo_contracts.redaction import DEFAULT_REDACTOR
from pydantic import ValidationError
from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from aeo_platform.goal_models import GoalVersion
from aeo_platform.mission_lifecycle import (
    MissionError,
    MissionErrorCode,
    apply_transition,
    required_transition_checks,
    validate_checkpoint,
    validate_gate,
)
from aeo_platform.mission_models import Mission, MissionCheckpoint, MissionEvent, MissionVersion
from aeo_platform.models import Asset, AuditEvent, Goal, Opportunity, Organization, OutboxEvent

MissionCommand = CreateMissionCommand | ReviseMissionCommand | TransitionCommand | CheckpointCommand


class MissionGateResolver(Protocol):
    """Production trust boundary, not implemented by this domain service.

    Resolve actor authorization from authenticated identity, actual current
    charter/ACL/warrant/policy, budget/lease/plan/sandbox/verifier services and
    persisted evidence. Bind results to context.digest. Any reservation,
    approval consumption or other transactional state must use this session
    and respect tenant-first locking. Never accept model/client facts.
    """

    async def resolve(
        self,
        session: AsyncSession,
        *,
        context: GateContext,
        mission: MissionView | None,
        command: MissionCommand,
    ) -> TrustedGateFacts | None: ...


def _actor_check(actor: Principal, tenant_id: UUID) -> None:
    if actor.tenant_id != tenant_id or actor.type not in {
        PrincipalType.HUMAN_USER,
        PrincipalType.SERVICE_WORKER,
    }:
        raise MissionError(MissionErrorCode.GATE_DENIED)


async def _lock_tenant(session: AsyncSession, tenant_id: UUID) -> None:
    # Compatible with the budget ledger's tenant-first lock order.
    tenant = await session.scalar(
        select(Organization.id).where(Organization.id == tenant_id).with_for_update(key_share=True)
    )
    if tenant is None:
        raise MissionError(MissionErrorCode.NOT_FOUND)


def _require_transaction(session: AsyncSession) -> None:
    if not session.in_transaction():
        raise RuntimeError("mission mutations require a caller-owned transaction")


def _checked_command[T: FrozenContract](command: T, expected: type[T], code: MissionErrorCode) -> T:
    # Revalidate even programmatically copied models; model_copy(update=...)
    # deliberately bypasses Pydantic validation.
    if not isinstance(command, expected):
        raise MissionError(code)
    try:
        return expected.model_validate(command.model_dump(mode="python"))
    except ValidationError as exc:
        raise MissionError(code) from exc


async def _clock(session: AsyncSession) -> datetime:
    now = await session.scalar(select(func.clock_timestamp()))
    if now is None or now.tzinfo is None or now.utcoffset() is None:
        raise MissionError(MissionErrorCode.LEDGER_INCONSISTENT)
    return now.astimezone(UTC)


def _safe_spec(spec: MissionSpec) -> MissionSpec:
    try:
        validated = MissionSpec.model_validate(spec.model_dump(mode="python"))
        serialized = validated.model_dump(mode="json")
        # Refuse obvious credential-bearing or personal data in stored specs.
        # This is a supplementary, best-effort filter, not a DLP guarantee.
        if DEFAULT_REDACTOR.document(serialized) != serialized:
            raise MissionError(MissionErrorCode.INVALID_SPEC)
        return validated
    except (ValidationError, TypeError) as exc:
        raise MissionError(MissionErrorCode.INVALID_SPEC) from exc


async def _validate_charter(
    session: AsyncSession, spec: MissionSpec, *, require_active: bool
) -> None:
    goal = await session.scalar(
        select(Goal)
        .where(Goal.tenant_id == spec.tenant_id, Goal.id == spec.goal_id)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    if goal is None or goal.current_version != spec.goal_version:
        raise MissionError(MissionErrorCode.GOAL_CHANGED)
    if require_active and goal.status != "active":
        raise MissionError(MissionErrorCode.GOAL_CHANGED)
    charter = await session.scalar(
        select(GoalVersion).where(
            GoalVersion.tenant_id == spec.tenant_id,
            GoalVersion.goal_id == spec.goal_id,
            GoalVersion.version == spec.goal_version,
        )
    )
    try:
        if charter is None:
            raise MissionError(MissionErrorCode.GOAL_CHANGED)
        goal_spec = GoalSpec.model_validate(charter.spec)
    except ValidationError as exc:
        raise MissionError(MissionErrorCode.GOAL_CHANGED) from exc
    if (
        str(spec.target.asset_id) not in goal_spec.asset_scope
        or (
            spec.permissions.mode is PermissionMode.BRANCH_ONLY
            and goal_spec.autonomy_profile != "branch_only"
        )
        or Decimal(spec.resources.max_cost_microusd)
        > Decimal(str(goal_spec.spending.usd_per_mission)) * 1_000_000
        or (
            spec.outcome_measurement is not None
            and not set(spec.outcome_measurement.metric_refs)
            <= {item.id for item in goal_spec.measures}
        )
    ):
        raise MissionError(MissionErrorCode.INVALID_SPEC)
    asset = await session.scalar(
        select(Asset.id)
        .where(
            Asset.tenant_id == spec.tenant_id,
            Asset.id == spec.target.asset_id,
            Asset.status == "active",
        )
        .with_for_update(read=True)
    )
    if asset is None:
        raise MissionError(MissionErrorCode.INVALID_SPEC)
    if spec.opportunity_id is not None:
        opportunity = await session.scalar(
            select(Opportunity).where(
                Opportunity.tenant_id == spec.tenant_id, Opportunity.id == spec.opportunity_id
            )
        )
        if opportunity is None or opportunity.goal_id not in {None, spec.goal_id}:
            raise MissionError(MissionErrorCode.INVALID_SPEC)
    contact = await session.scalar(
        text("""
            SELECT EXISTS (
                SELECT 1 FROM identity.memberships AS m
                JOIN identity.users AS u ON u.id = m.user_id
                WHERE m.tenant_id = :tenant AND m.user_id = :contact
                AND m.status = 'active' AND u.status = 'active'
            )
        """),
        {"tenant": spec.tenant_id, "contact": spec.human_contact_id},
    )
    if not contact:
        raise MissionError(MissionErrorCode.INVALID_SPEC)


def _version_view(row: MissionVersion) -> MissionVersionView:
    try:
        spec = MissionSpec.model_validate(row.spec)
        if contract_digest(spec) != row.spec_digest:
            raise MissionError(MissionErrorCode.LEDGER_INCONSISTENT)
        return MissionVersionView(
            version=row.version,
            spec=spec,
            spec_digest=row.spec_digest,
            actor=Principal(id=row.actor_id, type=row.actor_type, tenant_id=row.tenant_id),
            created_at=row.created_at,
        )
    except ValidationError as exc:
        raise MissionError(MissionErrorCode.LEDGER_INCONSISTENT) from exc


def _checkpoint_view(row: MissionCheckpoint) -> CheckpointView:
    try:
        checkpoint = MissionCheckpointSpec.model_validate(row.checkpoint)
        if contract_digest(checkpoint) != row.digest or checkpoint.plan_version != row.plan_version:
            raise MissionError(MissionErrorCode.LEDGER_INCONSISTENT)
        return CheckpointView(
            id=row.id,
            sequence=row.sequence,
            digest=row.digest,
            recorded_at=row.recorded_at,
            checkpoint=checkpoint,
        )
    except ValidationError as exc:
        raise MissionError(MissionErrorCode.LEDGER_INCONSISTENT) from exc


def _event_view(row: MissionEvent) -> MissionEventView:
    return MissionEventView(
        id=row.id,
        mission_id=row.mission_id,
        tenant_id=row.tenant_id,
        sequence=row.sequence,
        plan_version=row.plan_version,
        operation_id=row.operation_id,
        event_type=row.event_type,
        actor=Principal(id=row.actor_id, type=row.actor_type, tenant_id=row.tenant_id),
        previous_state=row.previous_state,
        state=row.state,
        reason=row.reason,
        input_digest=row.input_digest,
        payload_digest=row.payload_digest,
        previous_event_id=row.previous_event_id,
        gate_id=row.gate_id,
        gate_digest=row.gate_digest,
        evidence_digest=row.evidence_digest,
        policy_decision_id=row.policy_decision_id,
        spec_digest=row.spec_digest,
        warrant_digest=row.warrant_digest,
        artifact_digest=row.artifact_digest,
        verification_id=row.verification_id,
        verification_digest=row.verification_digest,
        repair_failure_signature=row.repair_failure_signature,
        checkpoint_id=row.checkpoint_id,
        recorded_at=row.recorded_at,
    )


async def get_mission_version(
    session: AsyncSession, *, tenant_id: UUID, mission_id: UUID, version: int
) -> MissionVersionView | None:
    row = await session.scalar(
        select(MissionVersion).where(
            MissionVersion.tenant_id == tenant_id,
            MissionVersion.mission_id == mission_id,
            MissionVersion.version == version,
        )
    )
    return _version_view(row) if row is not None else None


async def get_mission(
    session: AsyncSession, *, tenant_id: UUID, mission_id: UUID
) -> MissionView | None:
    """Tenant-scoped consistent current view; caller enforces read ACLs."""
    row = await session.scalar(
        select(Mission)
        .where(Mission.tenant_id == tenant_id, Mission.id == mission_id)
        .execution_options(populate_existing=True)
    )
    if row is None:
        return None
    version = await get_mission_version(
        session, tenant_id=tenant_id, mission_id=mission_id, version=row.current_plan_version
    )
    if version is None:
        raise MissionError(MissionErrorCode.LEDGER_INCONSISTENT)
    spec = version.spec
    if (
        spec.id != row.id
        or spec.tenant_id != row.tenant_id
        or spec.goal_id != row.goal_id
        or spec.goal_version != row.goal_version
        or spec.target.asset_id != row.asset_id
        or spec.opportunity_id != row.opportunity_id
    ):
        raise MissionError(MissionErrorCode.LEDGER_INCONSISTENT)
    # Select only checkpoints within the observed row revision; a later
    # committed writer cannot leak its newer checkpoint into this snapshot.
    checkpoint_row = await session.scalar(
        select(MissionCheckpoint)
        .where(
            MissionCheckpoint.tenant_id == tenant_id,
            MissionCheckpoint.mission_id == mission_id,
            MissionCheckpoint.sequence <= row.row_version,
        )
        .order_by(MissionCheckpoint.sequence.desc())
        .limit(1)
    )
    try:
        warrant = Warrant.model_validate(row.warrant) if row.warrant is not None else None
        if warrant is not None and (
            contract_digest(warrant) != row.warrant_digest
            or warrant.version != row.warrant_version
            or warrant.policy_version != row.policy_version
            or warrant.plan_version != row.current_plan_version
            or warrant.id != row.id
            or warrant.tenant_id != row.tenant_id
            or warrant.goal_id != row.goal_id
            or warrant.goal_version != row.goal_version
        ):
            raise MissionError(MissionErrorCode.LEDGER_INCONSISTENT)
        if (
            row.repair_cycles != len(row.repair_failures)
            or row.repair_cycles > spec.resources.max_repair_cycles
        ):
            raise MissionError(MissionErrorCode.LEDGER_INCONSISTENT)
        return MissionView(
            spec=spec,
            current_plan_version=row.current_plan_version,
            row_version=row.row_version,
            state=row.state,
            warrant=warrant,
            repair_failures=tuple(row.repair_failures),
            candidate_artifact_digest=row.candidate_artifact_digest,
            verified_artifact_digest=row.verified_artifact_digest,
            delivered_artifact_digest=row.delivered_artifact_digest,
            started_at=row.started_at,
            execution_started_sequence=row.execution_started_sequence,
            checkpoint=_checkpoint_view(checkpoint_row) if checkpoint_row else None,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )
    except ValidationError as exc:
        raise MissionError(MissionErrorCode.LEDGER_INCONSISTENT) from exc


def _check_page(after_sequence: int, limit: int) -> None:
    if (
        type(after_sequence) is not int
        or after_sequence < 0
        or type(limit) is not int
        or not 1 <= limit <= 1000
    ):
        raise ValueError("invalid mission ledger page")


async def list_mission_events(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    mission_id: UUID,
    after_sequence: int = 0,
    limit: int = 100,
) -> tuple[MissionEventView, ...]:
    _check_page(after_sequence, limit)
    rows = await session.scalars(
        select(MissionEvent)
        .where(
            MissionEvent.tenant_id == tenant_id,
            MissionEvent.mission_id == mission_id,
            MissionEvent.sequence > after_sequence,
        )
        .order_by(MissionEvent.sequence)
        .limit(limit)
    )
    return tuple(_event_view(row) for row in rows)


async def list_mission_checkpoints(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    mission_id: UUID,
    after_sequence: int = 0,
    limit: int = 100,
) -> tuple[CheckpointView, ...]:
    _check_page(after_sequence, limit)
    rows = await session.scalars(
        select(MissionCheckpoint)
        .where(
            MissionCheckpoint.tenant_id == tenant_id,
            MissionCheckpoint.mission_id == mission_id,
            MissionCheckpoint.sequence > after_sequence,
        )
        .order_by(MissionCheckpoint.sequence)
        .limit(limit)
    )
    return tuple(_checkpoint_view(row) for row in rows)


async def _require_mission(session: AsyncSession, tenant_id: UUID, mission_id: UUID) -> MissionView:
    result = await get_mission(session, tenant_id=tenant_id, mission_id=mission_id)
    if result is None:
        raise MissionError(MissionErrorCode.NOT_FOUND)
    return result


def _context(
    actor: Principal,
    operation: MissionOperation,
    command: MissionCommand,
    spec: MissionSpec,
    mission: MissionView | None,
) -> GateContext:
    return GateContext(
        operation=operation,
        actor=actor,
        mission_id=spec.id,
        tenant_id=spec.tenant_id,
        goal_id=spec.goal_id,
        goal_version=spec.goal_version,
        asset_id=spec.target.asset_id,
        row_version=mission.row_version if mission else 0,
        plan_version=mission.current_plan_version if mission else 1,
        spec_digest=contract_digest(spec),
        command_digest=contract_digest(command),
        current_state=mission.state if mission else None,
        target_state=(
            command.target
            if isinstance(command, TransitionCommand) and operation is not MissionOperation.REPLAY
            else None
        ),
    )


async def _resolve(
    session: AsyncSession,
    resolver: MissionGateResolver | None,
    context: GateContext,
    mission: MissionView | None,
    command: MissionCommand,
    required: frozenset[GateCheck],
) -> tuple[TrustedGateFacts, datetime]:
    if resolver is None:
        raise MissionError(MissionErrorCode.GATE_UNAVAILABLE)
    try:
        facts = await resolver.resolve(session, context=context, mission=mission, command=command)
    except Exception as exc:
        raise MissionError(MissionErrorCode.GATE_UNAVAILABLE) from exc
    now = await _clock(session)
    return validate_gate(context, facts, now, required), now


async def _replay(
    session: AsyncSession,
    mission: MissionView,
    actor: Principal,
    command: MissionCommand,
    resolver: MissionGateResolver | None,
) -> MissionMutationResult | None:
    event = await session.scalar(
        select(MissionEvent).where(
            MissionEvent.tenant_id == mission.spec.tenant_id,
            MissionEvent.mission_id == mission.spec.id,
            MissionEvent.operation_id == command.operation_id,
        )
    )
    if event is None:
        return None
    if (
        event.input_digest != contract_digest(command)
        or event.actor_id != actor.id
        or event.actor_type != actor.type
    ):
        raise MissionError(MissionErrorCode.CONFLICT)
    # Replays can expose a newer current state. Recheck current read access
    # through a read-only gate; never repeat reservation/approval side effects.
    await _resolve(
        session,
        resolver,
        _context(actor, MissionOperation.REPLAY, command, mission.spec, mission),
        mission,
        command,
        frozenset({GateCheck.ACTOR_AUTHORIZED}),
    )
    # Replay is a receipt for the original revision, not a new transition,
    # permit, checkpoint or execution authorization.
    return MissionMutationResult(
        mission=mission, event_id=event.id, event_sequence=event.sequence, replayed=True
    )


def _row_values(view: MissionView) -> dict:
    warrant = view.warrant
    return {
        "current_plan_version": view.current_plan_version,
        "row_version": view.row_version,
        "state": view.state.value,
        "warrant": warrant.model_dump(mode="json") if warrant else None,
        "warrant_version": warrant.version if warrant else None,
        "policy_version": warrant.policy_version if warrant else None,
        "warrant_digest": contract_digest(warrant) if warrant else None,
        "repair_cycles": view.repair_cycles,
        "repair_failures": list(view.repair_failures),
        "candidate_artifact_digest": view.candidate_artifact_digest,
        "verified_artifact_digest": view.verified_artifact_digest,
        "delivered_artifact_digest": view.delivered_artifact_digest,
        "started_at": view.started_at,
        "execution_started_sequence": view.execution_started_sequence,
        "updated_at": view.updated_at,
    }


async def _cas(session: AsyncSession, previous: MissionView, next_view: MissionView) -> None:
    updated = await session.scalar(
        update(Mission)
        .where(
            Mission.tenant_id == previous.spec.tenant_id,
            Mission.id == previous.spec.id,
            Mission.row_version == previous.row_version,
        )
        .values(**_row_values(next_view))
        .returning(Mission.id)
        .execution_options(synchronize_session=False)
    )
    if updated is None:
        raise MissionError(MissionErrorCode.STALE_VERSION)


def _append_version(session: AsyncSession, view: MissionView, actor: Principal) -> None:
    session.add(
        MissionVersion(
            tenant_id=view.spec.tenant_id,
            mission_id=view.spec.id,
            version=view.current_plan_version,
            spec=view.spec.model_dump(mode="json"),
            spec_digest=contract_digest(view.spec),
            actor_id=actor.id,
            actor_type=actor.type.value,
            created_at=view.updated_at,
        )
    )


def _event_type(operation: MissionOperation, state: MissionState) -> str:
    if operation is MissionOperation.CREATE:
        return "mission.created"
    if operation is MissionOperation.REVISE:
        return "mission.revised"
    if operation is MissionOperation.CHECKPOINT:
        return "mission.checkpoint.recorded"
    return {
        MissionState.EXECUTING: "mission.started",
        MissionState.BLOCKED: "mission.blocked",
        MissionState.CANCELLED: "mission.cancelled",
        MissionState.COMPLETED_WITHOUT_OUTCOME: "mission.completed",
    }.get(state, f"mission.state.{state.value.lower()}")


async def _append_event(
    session: AsyncSession,
    previous: MissionView | None,
    next_view: MissionView,
    operation: MissionOperation,
    command: MissionCommand,
    actor: Principal,
    facts: TrustedGateFacts,
) -> MissionMutationResult:
    previous_event_id = None
    if previous is not None:
        previous_event_id = await session.scalar(
            select(MissionEvent.id).where(
                MissionEvent.tenant_id == previous.spec.tenant_id,
                MissionEvent.mission_id == previous.spec.id,
                MissionEvent.sequence == previous.row_version,
            )
        )
        if previous_event_id is None:
            raise MissionError(MissionErrorCode.LEDGER_INCONSISTENT)
    event_id = uuid4()
    spec = next_view.spec
    state = next_view.state
    now = next_view.updated_at
    reason = command.reason if isinstance(command, TransitionCommand) else MissionReason.NORMAL
    verification = (
        facts.verification
        if operation is MissionOperation.TRANSITION
        and previous is not None
        and previous.state is MissionState.VERIFYING
        and state in {MissionState.REPAIRING, MissionState.READY_TO_DELIVER, MissionState.FAILED}
        else None
    )
    checkpoint = next_view.checkpoint if operation is MissionOperation.CHECKPOINT else None
    artifact_digest = (
        checkpoint.checkpoint.artifact_digest
        if checkpoint is not None
        else next_view.delivered_artifact_digest
        or next_view.verified_artifact_digest
        or next_view.candidate_artifact_digest
    )
    event_type = _event_type(operation, state)
    payload = {
        "mission_id": str(spec.id),
        "goal_id": str(spec.goal_id),
        "goal_version": spec.goal_version,
        "plan_version": next_view.current_plan_version,
        "row_version": next_view.row_version,
        "operation_id": str(command.operation_id),
        "previous_state": previous.state.value if previous else None,
        "state": state.value,
        "reason": reason.value,
        "spec_digest": contract_digest(spec),
        "input_digest": contract_digest(command),
        "gate_id": str(facts.gate_id),
        "gate_digest": contract_digest(facts),
        "evidence_digest": facts.evidence_digest,
        "warrant_digest": contract_digest(next_view.warrant) if next_view.warrant else None,
        "artifact_digest": artifact_digest,
        "verification_id": str(verification.evidence_id) if verification else None,
        "verification_digest": verification.report_digest if verification else None,
        "repair_failure_signature": verification.failure_signature if verification else None,
        "repair_cycles": next_view.repair_cycles,
        "checkpoint_id": str(checkpoint.id) if checkpoint else None,
        "checkpoint_digest": checkpoint.digest if checkpoint else None,
    }
    payload_digest = digest_tool_arguments(payload)
    session.add(
        MissionEvent(
            id=event_id,
            tenant_id=spec.tenant_id,
            mission_id=spec.id,
            sequence=next_view.row_version,
            plan_version=next_view.current_plan_version,
            operation_id=command.operation_id,
            event_type=event_type,
            actor_id=actor.id,
            actor_type=actor.type.value,
            previous_state=payload["previous_state"],
            state=state.value,
            reason=reason.value,
            input_digest=payload["input_digest"],
            payload_digest=payload_digest,
            previous_event_id=previous_event_id,
            gate_id=facts.gate_id,
            gate_digest=payload["gate_digest"],
            evidence_digest=facts.evidence_digest,
            policy_decision_id=facts.policy_decision_id,
            spec_digest=payload["spec_digest"],
            warrant_digest=payload["warrant_digest"],
            artifact_digest=artifact_digest,
            verification_id=verification.evidence_id if verification else None,
            verification_digest=payload["verification_digest"],
            repair_failure_signature=payload["repair_failure_signature"],
            checkpoint_id=checkpoint.id if checkpoint else None,
            recorded_at=now,
        )
    )
    actor_label = f"{actor.type.value}:{actor.id}"
    # Strict inserts: duplicate aggregate sequence or event ID must fail the
    # entire mutation rather than silently suppressing the outbox event.
    session.add(
        OutboxEvent(
            id=event_id,
            tenant_id=spec.tenant_id,
            event_type=event_type,
            event_version=1,
            aggregate_type="mission",
            aggregate_id=spec.id,
            aggregate_version=next_view.row_version,
            occurred_at=now,
            observed_at=now,
            actor=actor_label,
            correlation_id=spec.id,
            causation_id=previous_event_id,
            policy_decision_id=facts.policy_decision_id,
            payload=payload,
            payload_digest=payload_digest,
        )
    )
    session.add(
        AuditEvent(
            id=event_id,
            tenant_id=spec.tenant_id,
            actor=actor_label,
            action=event_type,
            resource_type="mission",
            resource_id=str(spec.id),
            outcome="recorded",
            reason_code=reason.value,
            correlation_id=spec.id,
            details={
                **payload,
                "policy_decision_id": str(facts.policy_decision_id)
                if facts.policy_decision_id
                else None,
            },
            created_at=now,
        )
    )
    await session.flush()
    return MissionMutationResult(
        mission=next_view, event_id=event_id, event_sequence=next_view.row_version, replayed=False
    )


async def create_mission(
    session: AsyncSession,
    *,
    actor: Principal,
    command: CreateMissionCommand,
    resolver: MissionGateResolver | None = None,
) -> MissionMutationResult:
    """Create a PROPOSED mission/version 1 with no warrant or execution authority."""
    _require_transaction(session)
    command = _checked_command(command, CreateMissionCommand, MissionErrorCode.INVALID_SPEC)
    spec = _safe_spec(command.spec)
    _actor_check(actor, spec.tenant_id)
    async with session.begin_nested():
        await _lock_tenant(session, spec.tenant_id)
        existing = await get_mission(session, tenant_id=spec.tenant_id, mission_id=spec.id)
        if existing is not None:
            replay = await _replay(session, existing, actor, command, resolver)
            if replay is not None:
                return replay
            raise MissionError(MissionErrorCode.CONFLICT)
        await _validate_charter(session, spec, require_active=False)
        facts, now = await _resolve(
            session,
            resolver,
            _context(actor, MissionOperation.CREATE, command, spec, None),
            None,
            command,
            frozenset({GateCheck.ACTOR_AUTHORIZED}),
        )
        view = MissionView(
            spec=spec,
            current_plan_version=1,
            row_version=1,
            state=MissionState.PROPOSED,
            warrant=None,
            repair_failures=(),
            candidate_artifact_digest=None,
            verified_artifact_digest=None,
            delivered_artifact_digest=None,
            started_at=None,
            execution_started_sequence=None,
            checkpoint=None,
            created_at=now,
            updated_at=now,
        )
        inserted = await session.scalar(
            insert(Mission)
            .values(
                id=spec.id,
                tenant_id=spec.tenant_id,
                goal_id=spec.goal_id,
                goal_version=spec.goal_version,
                asset_id=spec.target.asset_id,
                opportunity_id=spec.opportunity_id,
                created_at=now,
                **_row_values(view),
            )
            .on_conflict_do_nothing(index_elements=[Mission.id])
            .returning(Mission.id)
        )
        if inserted is None:
            raise MissionError(MissionErrorCode.CONFLICT)
        _append_version(session, view, actor)
        await session.flush()
        return await _append_event(
            session, None, view, MissionOperation.CREATE, command, actor, facts
        )


async def revise_proposed_mission(
    session: AsyncSession,
    *,
    actor: Principal,
    command: ReviseMissionCommand,
    resolver: MissionGateResolver | None = None,
) -> MissionMutationResult:
    """Append a new immutable proposal version before eligibility begins."""
    _require_transaction(session)
    command = _checked_command(command, ReviseMissionCommand, MissionErrorCode.INVALID_SPEC)
    spec = _safe_spec(command.spec)
    _actor_check(actor, spec.tenant_id)
    async with session.begin_nested():
        await _lock_tenant(session, spec.tenant_id)
        mission = await _require_mission(session, spec.tenant_id, spec.id)
        replay = await _replay(session, mission, actor, command, resolver)
        if replay is not None:
            return replay
        if mission.row_version != command.expected_row_version:
            raise MissionError(MissionErrorCode.STALE_VERSION)
        if mission.state is not MissionState.PROPOSED:
            raise MissionError(MissionErrorCode.INVALID_STATE)
        if (
            spec.goal_id != mission.spec.goal_id
            or spec.goal_version != mission.spec.goal_version
            or spec.target.asset_id != mission.spec.target.asset_id
            or spec.opportunity_id != mission.spec.opportunity_id
            or spec == mission.spec
        ):
            raise MissionError(MissionErrorCode.INVALID_SPEC)
        await _validate_charter(session, spec, require_active=False)
        facts, now = await _resolve(
            session,
            resolver,
            _context(actor, MissionOperation.REVISE, command, spec, mission),
            mission,
            command,
            frozenset({GateCheck.ACTOR_AUTHORIZED}),
        )
        updated = mission.model_copy(
            update={
                "spec": spec,
                "current_plan_version": mission.current_plan_version + 1,
                "row_version": mission.row_version + 1,
                "updated_at": now,
            }
        )
        _append_version(session, updated, actor)
        await session.flush()
        await _cas(session, mission, updated)
        return await _append_event(
            session, mission, updated, MissionOperation.REVISE, command, actor, facts
        )


async def transition_mission(
    session: AsyncSession,
    *,
    actor: Principal,
    mission_id: UUID,
    command: TransitionCommand,
    resolver: MissionGateResolver | None = None,
) -> MissionMutationResult:
    """CAS lifecycle transition with bound trusted gates and durable audit/outbox."""
    _require_transaction(session)
    command = _checked_command(command, TransitionCommand, MissionErrorCode.INVALID_STATE)
    _actor_check(actor, actor.tenant_id)
    async with session.begin_nested():
        await _lock_tenant(session, actor.tenant_id)
        mission = await _require_mission(session, actor.tenant_id, mission_id)
        replay = await _replay(session, mission, actor, command, resolver)
        if replay is not None:
            return replay
        if mission.row_version != command.expected_row_version:
            raise MissionError(MissionErrorCode.STALE_VERSION)
        checks = required_transition_checks(mission.state, command.target)
        # A revoked/stale goal cannot progress toward execution. Safe stop,
        # reconciliation and historical outcome reporting remain possible.
        if GateCheck.CURRENT_AUTHORITY in checks or GateCheck.ELIGIBILITY_INPUTS in checks:
            await _validate_charter(session, mission.spec, require_active=True)
        facts, now = await _resolve(
            session,
            resolver,
            _context(actor, MissionOperation.TRANSITION, command, mission.spec, mission),
            mission,
            command,
            checks,
        )
        updated = apply_transition(mission, command.target, facts, now).model_copy(
            update={
                "row_version": mission.row_version + 1,
                "updated_at": now,
            }
        )
        await _cas(session, mission, updated)
        return await _append_event(
            session, mission, updated, MissionOperation.TRANSITION, command, actor, facts
        )


async def record_mission_checkpoint(
    session: AsyncSession,
    *,
    actor: Principal,
    mission_id: UUID,
    command: CheckpointCommand,
    resolver: MissionGateResolver | None = None,
) -> MissionMutationResult:
    """Append a trusted, monotonic checkpoint; never resume a tool automatically."""
    _require_transaction(session)
    command = _checked_command(command, CheckpointCommand, MissionErrorCode.CHECKPOINT_INVALID)
    _actor_check(actor, actor.tenant_id)
    async with session.begin_nested():
        await _lock_tenant(session, actor.tenant_id)
        mission = await _require_mission(session, actor.tenant_id, mission_id)
        replay = await _replay(session, mission, actor, command, resolver)
        if replay is not None:
            return replay
        if mission.row_version != command.expected_row_version:
            raise MissionError(MissionErrorCode.STALE_VERSION)
        validate_checkpoint(mission, command.checkpoint)
        facts, now = await _resolve(
            session,
            resolver,
            _context(actor, MissionOperation.CHECKPOINT, command, mission.spec, mission),
            mission,
            command,
            frozenset({GateCheck.ACTOR_AUTHORIZED, GateCheck.CHECKPOINT_VERIFIED}),
        )
        checkpoint = CheckpointView(
            id=uuid4(),
            sequence=mission.row_version + 1,
            digest=contract_digest(command.checkpoint),
            recorded_at=now,
            checkpoint=command.checkpoint,
        )
        updated = mission.model_copy(
            update={
                "checkpoint": checkpoint,
                "row_version": checkpoint.sequence,
                "updated_at": now,
            }
        )
        await _cas(session, mission, updated)
        session.add(
            MissionCheckpoint(
                id=checkpoint.id,
                tenant_id=mission.spec.tenant_id,
                mission_id=mission_id,
                sequence=checkpoint.sequence,
                plan_version=mission.current_plan_version,
                digest=checkpoint.digest,
                checkpoint=checkpoint.checkpoint.model_dump(mode="json"),
                recorded_at=now,
            )
        )
        await session.flush()
        return await _append_event(
            session, mission, updated, MissionOperation.CHECKPOINT, command, actor, facts
        )
