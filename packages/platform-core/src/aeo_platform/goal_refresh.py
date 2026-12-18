"""Bounded, rotating goal health sweep for trusted worker processes."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import structlog
from aeo_contracts.goals import GoalLifecycle
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aeo_platform.goal_collection import collect_for_locked_goal
from aeo_platform.goals import refresh_goal
from aeo_platform.models import Goal

logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class GoalSweep:
    next_cursor: UUID | None
    checked: int
    degraded: int
    skipped: int
    failed: int


async def refresh_active_goals(
    factory: async_sessionmaker[AsyncSession],
    *,
    now: datetime,
    cursor: UUID | None = None,
    limit: int = 50,
    tenant_scope: UUID | None = None,
) -> GoalSweep:
    """Sweep all active goals, or restrict a trusted worker to one tenant."""
    if not 1 <= limit <= 100:
        raise ValueError("Sweep limit must be between 1 and 100")
    if now.utcoffset() is None:
        raise ValueError("Sweep time must be timezone aware")
    async with factory() as session:
        statement = select(Goal.id, Goal.tenant_id).where(Goal.status == GoalLifecycle.ACTIVE.value)
        if tenant_scope is not None:
            statement = statement.where(Goal.tenant_id == tenant_scope)
        if cursor is not None:
            statement = statement.where(Goal.id > cursor)
        rows = list((await session.execute(statement.order_by(Goal.id).limit(limit))).all())

    checked = degraded = skipped = failed = 0
    for goal_id, tenant_id in rows:
        try:
            async with factory.begin() as session:
                locked = await session.scalar(
                    select(Goal)
                    .where(
                        Goal.id == goal_id,
                        Goal.tenant_id == tenant_id,
                        Goal.status == GoalLifecycle.ACTIVE.value,
                    )
                    .with_for_update(skip_locked=True)
                )
                if locked is None:
                    skipped += 1
                    continue
                await collect_for_locked_goal(session, locked, now=now)
                result = await refresh_goal(session, tenant_id, goal_id, now=now)
                was_degraded = result["status"]["lifecycle"] == GoalLifecycle.DEGRADED.value
            # Count only after successful commit.
            checked += 1
            degraded += int(was_degraded)
        except Exception as error:
            failed += 1
            logger.warning(
                "goal_health_check_failed",
                goal_id=str(goal_id),
                tenant_id=str(tenant_id),
                error_type=type(error).__name__,
            )
    return GoalSweep(
        rows[-1][0] if len(rows) == limit else None, checked, degraded, skipped, failed
    )
