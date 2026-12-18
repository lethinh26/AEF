"""Tenant-scoped Goal OS service; callers own the surrounding transaction.

Only trusted, authenticated principals may call owner operations. Measurement
ingestion and refresh are internal service boundaries, not user-provided claims.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from aeo_contracts.ci_metrics import CI_SUCCESS_SOURCE
from aeo_contracts.events import EventEnvelope
from aeo_contracts.goals import (
    EngineeringGoal,
    GoalHealth,
    GoalLifecycle,
    GoalMetadata,
    GoalSpec,
    GoalStatus,
    MeasurementSample,
    evaluate_goal_health,
    next_lifecycle,
)
from pydantic import ValidationError
from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from aeo_platform.ci_metrics import read_ci_measurement
from aeo_platform.goal_models import GoalMeasurement, GoalVersion
from aeo_platform.models import Asset, AuditEvent, Goal
from aeo_platform.outbox import append_event


@dataclass(frozen=True, slots=True)
class GoalPrincipal:
    tenant_id: UUID
    user_id: UUID


class GoalError(ValueError):
    def __init__(self, code: str, message: str, status: int = 409):
        super().__init__(message)
        self.code = code
        self.status = status


async def active_member(session: AsyncSession, principal: GoalPrincipal) -> bool:
    result = await session.scalar(
        text(
            """
            SELECT EXISTS (
                SELECT 1 FROM identity.memberships AS m
                JOIN identity.users AS u ON u.id = m.user_id
                JOIN identity.organizations AS o ON o.id = m.tenant_id
                WHERE m.tenant_id = :tenant_id AND m.user_id = :user_id
                AND m.status = 'active' AND u.status = 'active' AND o.status = 'active'
            )
            """
        ),
        {"tenant_id": principal.tenant_id, "user_id": principal.user_id},
    )
    return bool(result)


async def require_active_member(session: AsyncSession, principal: GoalPrincipal) -> None:
    if not await active_member(session, principal):
        raise GoalError("goal_owner_not_authorized", "Active tenant membership is required", 403)


async def _resolve_scope(
    session: AsyncSession, principal: GoalPrincipal, spec: GoalSpec
) -> GoalSpec:
    references: list[UUID | str] = []
    for ref in spec.asset_scope:
        try:
            references.append(UUID(ref))
        except ValueError:
            references.append(ref)
    rows = await session.execute(
        select(Asset.id, Asset.canonical_ref).where(
            Asset.tenant_id == principal.tenant_id,
            Asset.status == "active",
            or_(
                Asset.id.in_([ref for ref in references if isinstance(ref, UUID)]),
                Asset.canonical_ref.in_([ref for ref in references if isinstance(ref, str)]),
            ),
            text(
                """
                EXISTS (
                    SELECT 1 FROM identity.asset_acl AS acl
                    WHERE acl.tenant_id = identity.assets.tenant_id
                    AND acl.asset_id = identity.assets.id
                    AND acl.principal_type = 'human_user' AND acl.principal_id = :user_id
                    AND acl.permission IN ('read', 'repo_read', 'observe')
                )
                """
            ),
        ),
        {"user_id": principal.user_id},
    )
    resolved: dict[UUID | str, UUID] = {}
    for asset_id, canonical_ref in rows:
        resolved[asset_id] = asset_id
        resolved[canonical_ref] = asset_id
    asset_ids = []
    for ref in references:
        asset_id = resolved.get(ref)
        if asset_id is None:
            raise GoalError("goal_scope_not_authorized", "Asset scope is unavailable", 403)
        asset_ids.append(str(asset_id))
    if len(set(asset_ids)) != len(asset_ids):
        raise GoalError("goal_scope_duplicate", "Asset scope resolves to duplicate assets", 422)
    return spec.model_copy(update={"asset_scope": tuple(asset_ids)})


async def _goal(
    session: AsyncSession,
    tenant_id: UUID,
    goal_id: UUID,
    *,
    owner_id: UUID | None = None,
    lock: bool = False,
) -> Goal:
    statement = select(Goal).where(Goal.tenant_id == tenant_id, Goal.id == goal_id)
    if owner_id is not None:
        statement = statement.where(Goal.owner_id == owner_id)
    if lock:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    goal = await session.scalar(statement)
    if goal is None:
        raise GoalError("goal_not_found", "Goal not found", 404)
    return goal


async def _owned_goal(
    session: AsyncSession,
    principal: GoalPrincipal,
    goal_id: UUID,
    *,
    lock: bool = False,
    expected_row_version: int | None = None,
) -> Goal:
    await require_active_member(session, principal)
    goal = await _goal(session, principal.tenant_id, goal_id, owner_id=principal.user_id, lock=lock)
    if expected_row_version is not None and goal.row_version != expected_row_version:
        raise GoalError("goal_version_conflict", "Goal changed; reload its current version", 412)
    return goal


async def _spec(session: AsyncSession, goal: Goal) -> GoalSpec:
    version = await session.scalar(
        select(GoalVersion).where(
            GoalVersion.tenant_id == goal.tenant_id,
            GoalVersion.goal_id == goal.id,
            GoalVersion.version == goal.current_version,
        )
    )
    if version is None:
        raise GoalError("goal_charter_missing", "Goal has no current charter")
    try:
        return GoalSpec.model_validate(version.spec)
    except ValidationError as error:
        raise GoalError("goal_charter_invalid", "Goal charter requires repair") from error


async def authorize_goal_replay(
    session: AsyncSession, principal: GoalPrincipal, snapshot: dict[str, Any]
) -> None:
    """Never disclose cached goal evidence after its original scope is revoked."""
    try:
        metadata = GoalMetadata.model_validate(snapshot["metadata"])
        spec = GoalSpec.model_validate(snapshot["spec"])
    except (ValidationError, KeyError, TypeError) as error:
        raise GoalError("goal_replay_invalid", "Stored goal response is unavailable") from error
    await _owned_goal(session, principal, metadata.id)
    if metadata.tenant_id != principal.tenant_id or metadata.owner_user_id != principal.user_id:
        raise GoalError("goal_not_found", "Goal not found", 404)
    if snapshot.get("health", {}).get("scope_authorized", True):
        await _resolve_scope(session, principal, spec)


def _add_version(session: AsyncSession, goal: Goal, spec: GoalSpec, actor: UUID) -> None:
    session.add(
        GoalVersion(
            tenant_id=goal.tenant_id,
            goal_id=goal.id,
            version=goal.current_version,
            spec=spec.model_dump(mode="json"),
            created_by=actor,
        )
    )


async def _record_change(
    session: AsyncSession,
    goal: Goal,
    *,
    action: str,
    actor: str,
    now: datetime,
    reason: str | None = None,
    evidence: dict[str, Any] | None = None,
    guardrails: list[dict[str, Any]] | None = None,
) -> None:
    # Row revision is distinct from the immutable charter version, so lifecycle
    # events never collide with a charter edit in the transactional outbox.
    payload = {
        "status": goal.status,
        "goal_version": goal.current_version,
        "row_version": goal.row_version,
    }
    if reason:
        payload["reason_code"] = reason
    if evidence is not None:
        payload["measurement"] = evidence
    if guardrails is not None:
        payload["guardrails"] = guardrails
    correlation_id = uuid4()
    session.add(
        AuditEvent(
            id=uuid4(),
            tenant_id=goal.tenant_id,
            actor=actor,
            action=action,
            resource_type="goal",
            resource_id=str(goal.id),
            outcome="success",
            reason_code=reason,
            correlation_id=correlation_id,
            details=payload,
        )
    )
    await append_event(
        session,
        EventEnvelope(
            event_id=uuid4(),
            event_type=action,
            event_version=1,
            aggregate_type="goal",
            aggregate_id=goal.id,
            aggregate_version=goal.row_version,
            tenant_id=goal.tenant_id,
            occurred_at=now,
            observed_at=now,
            actor=actor,
            correlation_id=correlation_id,
            payload=payload,
        ),
    )


def _actor(principal: GoalPrincipal) -> str:
    return f"human_user:{principal.user_id}"


def _touch(goal: Goal, now: datetime) -> None:
    goal.row_version += 1
    goal.updated_at = now


async def _latest_samples(session: AsyncSession, goal: Goal) -> list[MeasurementSample]:
    rows = await session.scalars(
        select(GoalMeasurement)
        .where(
            GoalMeasurement.tenant_id == goal.tenant_id,
            GoalMeasurement.goal_id == goal.id,
            GoalMeasurement.goal_version == goal.current_version,
        )
        .distinct(GoalMeasurement.metric_key)
        .order_by(
            GoalMeasurement.metric_key,
            GoalMeasurement.measured_at.desc(),
            GoalMeasurement.id,
        )
    )
    samples = []
    for row in rows:
        try:
            samples.append(
                MeasurementSample.model_validate(
                    {
                        "metric_id": row.metric_key,
                        "goal_version": row.goal_version,
                        "measured_at": row.measured_at,
                        "source": row.source_ref,
                        "window": row.observed_value["window"],
                        "value": row.observed_value["value"],
                        "sample_count": row.observed_value["sample_count"],
                        "ci_evidence": row.observed_value.get("ci_evidence"),
                    }
                )
            )
        except (ValidationError, KeyError, TypeError):
            # A corrupt latest observation is unavailable evidence. Never fall
            # back to an earlier valid value, which would mask an outage.
            continue
    return samples


async def goal_health(
    session: AsyncSession, goal: Goal, spec: GoalSpec, *, now: datetime
) -> GoalHealth:
    principal = GoalPrincipal(goal.tenant_id, goal.owner_id)
    authorized = await active_member(session, principal)
    if authorized:
        try:
            await _resolve_scope(session, principal, spec)
        except GoalError:
            authorized = False
    samples = await _latest_samples(session, goal) if authorized else []
    if authorized:
        ci_current = {}
        verified = []
        for sample in samples:
            if sample.source == CI_SUCCESS_SOURCE:
                if sample.window not in ci_current:
                    ci_current[sample.window] = await read_ci_measurement(
                        session,
                        goal.tenant_id,
                        spec.asset_scope,
                        sample.window,
                        now=now,
                        stale_hours=spec.escalation.stale_measurement_hours,
                    )
                if ci_current[sample.window] != sample.ci_evidence:
                    continue
            verified.append(sample)
        samples = verified
    result = evaluate_goal_health(
        spec,
        samples,
        goal_version=goal.current_version,
        lifecycle=GoalLifecycle(goal.status),
        last_reviewed_at=goal.last_reviewed_at,
        now=now,
    )
    if not authorized:
        return result.model_copy(
            update={"healthy": False, "write_eligible": False, "scope_authorized": False}
        )
    return result


async def _view(
    session: AsyncSession, goal: Goal, spec: GoalSpec, *, now: datetime
) -> dict[str, Any]:
    health = await goal_health(session, goal, spec, now=now)
    contract = EngineeringGoal(
        metadata=GoalMetadata(
            id=goal.id,
            tenant_id=goal.tenant_id,
            owner_user_id=goal.owner_id,
            version=goal.current_version,
        ),
        spec=spec,
        status=GoalStatus(lifecycle=GoalLifecycle(goal.status)),
    )
    return {
        **contract.model_dump(mode="json"),
        "row_version": goal.row_version,
        "last_reviewed_at": (
            goal.last_reviewed_at.isoformat() if goal.last_reviewed_at is not None else None
        ),
        "health": health.model_dump(mode="json"),
    }


async def create_goal(
    session: AsyncSession, principal: GoalPrincipal, spec: GoalSpec, *, now: datetime
) -> dict[str, Any]:
    await require_active_member(session, principal)
    spec = await _resolve_scope(session, principal, spec)
    if spec.horizon < now.date():
        raise GoalError("goal_horizon_expired", "Goal horizon is in the past", 422)
    goal = Goal(
        id=uuid4(),
        tenant_id=principal.tenant_id,
        owner_id=principal.user_id,
        current_version=1,
        row_version=1,
        status=GoalLifecycle.DRAFT.value,
        last_reviewed_at=now,
        created_at=now,
        updated_at=now,
    )
    session.add(goal)
    await session.flush()
    _add_version(session, goal, spec, principal.user_id)
    await session.flush()
    await _record_change(session, goal, action="goal.created", actor=_actor(principal), now=now)
    return await _view(session, goal, spec, now=now)


async def get_goal(
    session: AsyncSession, principal: GoalPrincipal, goal_id: UUID, *, now: datetime
) -> dict[str, Any]:
    goal = await _owned_goal(session, principal, goal_id)
    return await _view(session, goal, await _spec(session, goal), now=now)


async def list_goals(
    session: AsyncSession,
    principal: GoalPrincipal,
    *,
    now: datetime,
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    await require_active_member(session, principal)
    rows = await session.scalars(
        select(Goal)
        .where(Goal.tenant_id == principal.tenant_id, Goal.owner_id == principal.user_id)
        .order_by(Goal.created_at.desc(), Goal.id)
        .limit(limit)
        .offset(offset)
    )
    return [await _view(session, goal, await _spec(session, goal), now=now) for goal in rows]


async def replace_goal_spec(
    session: AsyncSession,
    principal: GoalPrincipal,
    goal_id: UUID,
    spec: GoalSpec,
    *,
    expected_row_version: int,
    now: datetime,
    reopen: bool = False,
) -> dict[str, Any]:
    goal = await _owned_goal(
        session, principal, goal_id, lock=True, expected_row_version=expected_row_version
    )
    state = GoalLifecycle(goal.status)
    if reopen:
        try:
            target = next_lifecycle(state, "reopen")
        except ValueError as error:
            raise GoalError("goal_invalid_transition", str(error)) from error
    elif state == GoalLifecycle.CLOSED:
        raise GoalError("goal_invalid_transition", "Closed goals must be reopened")
    elif state in (GoalLifecycle.ACTIVE, GoalLifecycle.DEGRADED):
        target = GoalLifecycle.VALIDATING
    else:
        target = state
    spec = await _resolve_scope(session, principal, spec)
    if spec.horizon < now.date():
        raise GoalError("goal_horizon_expired", "Goal horizon is in the past", 422)
    goal.current_version += 1
    goal.status = target.value
    goal.last_reviewed_at = now
    _touch(goal, now)
    _add_version(session, goal, spec, principal.user_id)
    await session.flush()
    await _record_change(
        session,
        goal,
        action="goal.reopened" if reopen else "goal.charter_updated",
        actor=_actor(principal),
        now=now,
    )
    return await _view(session, goal, spec, now=now)


async def transition_goal(
    session: AsyncSession,
    principal: GoalPrincipal,
    goal_id: UUID,
    action: str,
    *,
    expected_row_version: int,
    now: datetime,
) -> dict[str, Any]:
    if action not in {"validate", "activate", "suspend", "close", "review", "evaluate"}:
        raise GoalError("goal_invalid_transition", "Unknown owner goal action", 422)
    goal = await _owned_goal(
        session, principal, goal_id, lock=True, expected_row_version=expected_row_version
    )
    spec = await _spec(session, goal)
    state = GoalLifecycle(goal.status)
    if action == "evaluate":
        return await _refresh_locked(session, goal, spec, now=now, actor=_actor(principal))
    if action == "review":
        if state == GoalLifecycle.CLOSED:
            raise GoalError("goal_invalid_transition", "Closed goals cannot be reviewed")
        await _resolve_scope(session, principal, spec)
        goal.last_reviewed_at = now
        event = "goal.reviewed"
    else:
        health = await goal_health(session, goal, spec, now=now)
        if action == "validate":
            await _resolve_scope(session, principal, spec)
        try:
            target = next_lifecycle(state, action, healthy=health.healthy)
        except ValueError as error:
            raise GoalError("goal_invalid_transition", str(error)) from error
        goal.status = target.value
        event = {
            "validate": "goal.validating",
            "activate": "goal.activated",
            "suspend": "goal.suspended",
            "close": "goal.closed",
        }[action]
    _touch(goal, now)
    await _record_change(session, goal, action=event, actor=_actor(principal), now=now)
    return await _view(session, goal, spec, now=now)


async def _refresh_locked(
    session: AsyncSession, goal: Goal, spec: GoalSpec, *, now: datetime, actor: str
) -> dict[str, Any]:
    health = await goal_health(session, goal, spec, now=now)
    if goal.status == GoalLifecycle.ACTIVE.value and not health.healthy:
        goal.status = next_lifecycle(GoalLifecycle.ACTIVE, "degrade").value
        _touch(goal, now)
        if not health.scope_authorized:
            reason = "scope_or_owner_revoked"
        elif health.horizon_expired:
            reason = "goal_horizon_expired"
        elif health.review_due:
            reason = "goal_review_due"
        elif any(item.status == "breached" for item in health.guardrails):
            reason = "guardrail_breached"
        elif spec.autonomy_profile == "branch_only" and any(
            item.status == "unverified" for item in health.guardrails
        ):
            reason = "guardrail_unverified"
        else:
            reason = "measurement_unavailable"
        await _record_change(
            session,
            goal,
            action="goal.degraded",
            actor=actor,
            now=now,
            reason=reason,
            guardrails=[item.model_dump(mode="json") for item in health.guardrails],
        )
    return await _view(session, goal, spec, now=now)


async def refresh_goal(
    session: AsyncSession, tenant_id: UUID, goal_id: UUID, *, now: datetime
) -> dict[str, Any]:
    """Trusted periodic evaluator. Call in a transaction before scheduling writes."""
    goal = await _goal(session, tenant_id, goal_id, lock=True)
    return await _refresh_locked(
        session, goal, await _spec(session, goal), now=now, actor="service:goal-evaluator"
    )


async def record_goal_measurement(
    session: AsyncSession,
    tenant_id: UUID,
    goal_id: UUID,
    sample: MeasurementSample,
    *,
    now: datetime,
) -> dict[str, Any]:
    """Trusted collector only; no public HTTP route for asserting telemetry.

    Caller must verify source provenance before this method. The sample is
    accepted only for the pinned current version and its declared metric.
    """
    return await record_goal_measurements(session, tenant_id, goal_id, (sample,), now=now)


async def record_goal_measurements(
    session: AsyncSession,
    tenant_id: UUID,
    goal_id: UUID,
    samples: tuple[MeasurementSample, ...],
    *,
    now: datetime,
) -> dict[str, Any]:
    """Persist a coherent collection before reevaluating health once."""
    if not samples or len(samples) > 100 or len({s.metric_id for s in samples}) != len(samples):
        raise GoalError("goal_measurement_invalid", "Invalid measurement batch", 422)
    async with session.begin_nested():
        goal = await _goal(session, tenant_id, goal_id, lock=True)
        spec = await _spec(session, goal)
        for sample in samples:
            await _record_measurement_locked(session, goal, spec, sample, now=now)
        return await _refresh_locked(session, goal, spec, now=now, actor="service:goal-evaluator")


async def _record_measurement_locked(
    session: AsyncSession,
    goal: Goal,
    spec: GoalSpec,
    sample: MeasurementSample,
    *,
    now: datetime,
) -> None:
    tenant_id, goal_id = goal.tenant_id, goal.id
    if sample.goal_version != goal.current_version:
        raise GoalError("goal_measurement_version_conflict", "Measurement charter is not current")
    if goal.status == GoalLifecycle.CLOSED.value:
        raise GoalError("goal_invalid_transition", "Closed goals cannot receive measurements")
    measure = next((m for m in spec.measures if m.id == sample.metric_id), None)
    if (
        measure is None
        or measure.source != sample.source
        or measure.window != sample.window
        or sample.measured_at > now
    ):
        raise GoalError("goal_measurement_invalid", "Measurement does not match the charter", 422)
    if sample.source == CI_SUCCESS_SOURCE:
        principal = GoalPrincipal(tenant_id, goal.owner_id)
        await require_active_member(session, principal)
        await _resolve_scope(session, principal, spec)
        current = await read_ci_measurement(
            session,
            tenant_id,
            spec.asset_scope,
            sample.window,
            now=now,
            stale_hours=spec.escalation.stale_measurement_hours,
        )
        if current is None or current != sample.ci_evidence:
            raise GoalError(
                "goal_measurement_invalid", "CI population is unavailable or changed", 409
            )
    existing = await session.scalar(
        select(GoalMeasurement).where(
            GoalMeasurement.tenant_id == tenant_id,
            GoalMeasurement.goal_id == goal_id,
            GoalMeasurement.goal_version == sample.goal_version,
            GoalMeasurement.metric_key == sample.metric_id,
            GoalMeasurement.measured_at == sample.measured_at,
        )
    )
    payload = {
        "window": sample.window,
        "value": sample.value,
        "sample_count": sample.sample_count,
    }
    if sample.ci_evidence is not None:
        payload["ci_evidence"] = sample.ci_evidence.model_dump(mode="json")
    if existing is not None:
        if existing.source_ref != sample.source or existing.observed_value != payload:
            raise GoalError(
                "goal_measurement_conflict", "Conflicting measurement at the same timestamp"
            )
    else:
        measurement_id = uuid4()
        session.add(
            GoalMeasurement(
                id=measurement_id,
                tenant_id=tenant_id,
                goal_id=goal_id,
                goal_version=sample.goal_version,
                metric_key=sample.metric_id,
                measured_at=sample.measured_at,
                source_ref=sample.source,
                observed_value=payload,
            )
        )
        await session.flush()
        _touch(goal, now)
        await _record_change(
            session,
            goal,
            action="goal.measurement_recorded",
            actor="service:goal-measurement",
            now=now,
            evidence={
                "measurement_id": str(measurement_id),
                "metric_id": sample.metric_id,
                "sample_count": sample.sample_count,
                "measured_at": sample.measured_at.isoformat(),
                "population_digests": [
                    source.population_digest for source in sample.ci_evidence.sources
                ]
                if sample.ci_evidence
                else [],
            },
        )


async def goal_evidence(
    session: AsyncSession,
    principal: GoalPrincipal,
    goal_id: UUID,
    *,
    now: datetime,
    limit: int = 50,
) -> dict[str, Any]:
    goal = await _owned_goal(session, principal, goal_id)
    view = await _view(session, goal, await _spec(session, goal), now=now)
    versions = await session.scalars(
        select(GoalVersion)
        .where(GoalVersion.tenant_id == goal.tenant_id, GoalVersion.goal_id == goal.id)
        .order_by(GoalVersion.version.desc())
        .limit(limit)
    )
    events = await session.scalars(
        select(AuditEvent)
        .where(
            AuditEvent.tenant_id == goal.tenant_id,
            AuditEvent.resource_type == "goal",
            AuditEvent.resource_id == str(goal.id),
        )
        .order_by(AuditEvent.created_at.desc(), AuditEvent.id)
        .limit(limit)
    )
    measurements = []
    if view["health"]["scope_authorized"]:
        spec = await _spec(session, goal)
        for sample in await _latest_samples(session, goal):
            if sample.ci_evidence is not None:
                current = await read_ci_measurement(
                    session,
                    goal.tenant_id,
                    spec.asset_scope,
                    sample.window,
                    now=now,
                    stale_hours=spec.escalation.stale_measurement_hours,
                )
                if current == sample.ci_evidence:
                    measurements.append(sample.model_dump(mode="json"))
    return {
        "goal": view,
        "measurement_evidence": measurements,
        "versions": [
            {
                "version": row.version,
                "created_at": row.created_at.isoformat(),
                "created_by": str(row.created_by),
                "spec": row.spec,
            }
            for row in versions
        ],
        "audit": [
            {
                "action": row.action,
                "outcome": row.outcome,
                "reason_code": row.reason_code,
                "actor": row.actor,
                "created_at": row.created_at.isoformat(),
                "details": row.details,
            }
            for row in events
        ],
    }
