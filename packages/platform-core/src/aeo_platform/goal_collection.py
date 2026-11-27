"""Periodic collection of current, evidence-backed CI measurements."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import structlog
from aeo_contracts.ci_metrics import CI_SUCCESS_SOURCE
from aeo_contracts.goals import GoalLifecycle, MeasurementSample
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aeo_platform.ci_metrics import read_ci_measurement
from aeo_platform.goals import (
    GoalError,
    GoalPrincipal,
    _latest_samples,
    _resolve_scope,
    _spec,
    active_member,
    record_goal_measurements,
)
from aeo_platform.models import Goal

logger = structlog.get_logger(__name__)
_COLLECTABLE = (
    GoalLifecycle.DRAFT.value,
    GoalLifecycle.VALIDATING.value,
    GoalLifecycle.ACTIVE.value,
    GoalLifecycle.DEGRADED.value,
)


@dataclass(frozen=True, slots=True)
class CollectionSweep:
    next_cursor: UUID | None
    checked: int
    recorded: int
    failed: int


async def collect_for_locked_goal(
    session: AsyncSession,
    goal: Goal,
    *,
    now: datetime,
) -> int:
    """Caller owns the goal row lock and transaction."""
    spec = await _spec(session, goal)
    measures = [m for m in spec.measures if m.source == CI_SUCCESS_SOURCE]
    if not measures:
        return 0
    principal = GoalPrincipal(goal.tenant_id, goal.owner_id)
    if not await active_member(session, principal):
        return 0
    try:
        await _resolve_scope(session, principal, spec)
    except GoalError:
        return 0
    previous = {m.metric_id: m for m in await _latest_samples(session, goal)}
    populations = {}
    samples = []
    for measure in measures:
        if measure.window not in populations:
            populations[measure.window] = await read_ci_measurement(
                session,
                goal.tenant_id,
                spec.asset_scope,
                measure.window,
                now=now,
                stale_hours=spec.escalation.stale_measurement_hours,
            )
        evidence = populations[measure.window]
        if evidence is None:
            continue
        prior = previous.get(measure.id)
        if prior and prior.ci_evidence == evidence:
            continue
        samples.append(
            MeasurementSample(
                metric_id=measure.id,
                goal_version=goal.current_version,
                measured_at=now,
                source=measure.source,
                window=measure.window,
                value=evidence.value,
                sample_count=evidence.sample_count,
                ci_evidence=evidence,
            )
        )
    if samples:
        await record_goal_measurements(
            session,
            goal.tenant_id,
            goal.id,
            tuple(samples),
            now=now,
        )
    return len(samples)


async def collect_goal_ci_measurements(
    factory: async_sessionmaker[AsyncSession],
    *,
    now: datetime,
    cursor: UUID | None = None,
    limit: int = 50,
    tenant_scope: UUID | None = None,
) -> CollectionSweep:
    """Collect measurements globally or within one trusted tenant scope."""
    if not 1 <= limit <= 100 or now.utcoffset() is None:
        raise ValueError("Invalid measurement sweep bounds")
    async with factory() as session:
        query = select(Goal.id, Goal.tenant_id).where(Goal.status.in_(_COLLECTABLE))
        if tenant_scope is not None:
            query = query.where(Goal.tenant_id == tenant_scope)
        if cursor is not None:
            query = query.where(Goal.id > cursor)
        rows = (await session.execute(query.order_by(Goal.id).limit(limit))).all()

    checked = recorded = failed = 0
    for goal_id, tenant_id in rows:
        try:
            async with factory.begin() as session:
                goal = await session.scalar(
                    select(Goal)
                    .where(
                        Goal.id == goal_id,
                        Goal.tenant_id == tenant_id,
                        Goal.status.in_(_COLLECTABLE),
                    )
                    .with_for_update(skip_locked=True)
                )
                if goal is None:
                    continue
                count = await collect_for_locked_goal(session, goal, now=now)
            checked += 1
            recorded += count
        except Exception as error:
            failed += 1
            logger.warning(
                "goal_ci_collection_failed",
                goal_id=str(goal_id),
                tenant_id=str(tenant_id),
                error_type=type(error).__name__,
            )
    return CollectionSweep(rows[-1][0] if len(rows) == limit else None, checked, recorded, failed)
