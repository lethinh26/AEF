import asyncio
import os
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import structlog
from aeo_platform.bootstrap import LOCAL_ORGANIZATION_ID, ensure_configured_github_sources
from aeo_platform.config import get_settings
from aeo_platform.db import get_session_factory
from aeo_platform.goal_collection import collect_goal_ci_measurements
from aeo_platform.goal_refresh import refresh_active_goals
from aeo_platform.logging import configure_logging
from aeo_platform.models import Job, SourceConnection
from aeo_platform.source_jobs import queue_due_github_syncs
from sqlalchemy import and_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aeo_worker.artifact_cleanup import collect_expired_artifact_uploads
from aeo_worker.github_sync import handle_github_sync
from aeo_worker.leases import JobLease, JobLeaseLostError
from aeo_worker.opportunity_analysis import handle_github_opportunity_analysis

logger = structlog.get_logger(__name__)
JobHandler = Callable[[dict[str, Any], JobLease | None], Awaitable[None]]
LEASE_DURATION = timedelta(minutes=5)
HEARTBEAT_INTERVAL_SECONDS = 30


def _retry_deadline(now: datetime, seconds: int) -> datetime:
    try:
        return now + timedelta(seconds=max(1, seconds))
    except OverflowError:
        return datetime.max.replace(tzinfo=UTC)


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


@dataclass(frozen=True)
class ClaimedJob:
    id: UUID
    job_type: str
    payload: dict[str, Any]
    attempts: int
    max_attempts: int
    lease: JobLease


async def _handle_system_echo(payload: dict[str, Any], _lease: JobLease | None = None) -> None:
    logger.info("system_echo_job", payload_keys=sorted(payload.keys()))


HANDLERS: dict[str, JobHandler] = {
    "system.echo": _handle_system_echo,
    "github.sync": handle_github_sync,
    "opportunity.analyze_github": handle_github_opportunity_analysis,
}


async def claim_job(
    session_factory: async_sessionmaker[AsyncSession], worker_id: str
) -> ClaimedJob | None:
    now = datetime.now(UTC)
    async with session_factory() as session:
        async with session.begin():
            expired = await session.scalars(
                select(Job)
                .where(Job.status == "running", Job.locked_at <= now - LEASE_DURATION)
                .order_by(Job.locked_at)
                .limit(50)
                .with_for_update(skip_locked=True)
            )
            for stale_job in expired:
                stale_job.locked_at = None
                stale_job.locked_by = None
                stale_job.last_error = "Worker lease expired; execution may be retried"
                retry_at = now
                if stale_job.job_type == "github.sync":
                    source_id = stale_job.payload.get("source_connection_id")
                    if not source_id:
                        stale_job.last_error = (
                            "Worker lease expired; GitHub source connection is missing"
                        )
                        stale_job.status = "dead"
                        continue
                    try:
                        source_uuid = UUID(str(source_id))
                    except (TypeError, ValueError):
                        stale_job.last_error = (
                            "Worker lease expired; GitHub source connection id is invalid"
                        )
                        stale_job.status = "dead"
                        continue
                    source = await session.scalar(
                        select(SourceConnection)
                        .where(SourceConnection.id == source_uuid)
                        .with_for_update()
                    )
                    if source is None:
                        stale_job.last_error = (
                            "Worker lease expired; GitHub source connection no longer exists"
                        )
                        stale_job.status = "dead"
                        continue

                    retry_deadline = source.retry_after_at
                    if retry_deadline is not None:
                        retry_deadline = _as_utc(retry_deadline)
                        if retry_deadline > now:
                            retry_at = retry_deadline
                            if source.last_error_code is None:
                                source.last_error_code = "github_rate_limited"
                            source.sync_status = "failed"
                            source.next_sync_at = max(_as_utc(source.next_sync_at) or now, retry_at)
                            stale_job.last_error = (
                                "Worker lease expired; upstream retry deadline preserved"
                            )
                        else:
                            sync_started_at = _as_utc(source.last_sync_started_at)
                            sync_completed_at = _as_utc(source.last_sync_completed_at)
                            in_flight_sync_started_after_deadline = (
                                sync_started_at is not None
                                and sync_started_at >= retry_deadline
                                and (
                                    sync_completed_at is None or sync_completed_at < sync_started_at
                                )
                            )
                            if not in_flight_sync_started_after_deadline:
                                # A persisted cooldown is known and elapsed. Only
                                # discard it when no incomplete sync began after it.
                                source.retry_after_at = None
                                source.sync_status = "failed"
                                source.next_sync_at = now
                            else:
                                retry_deadline = None
                    if retry_deadline is None:
                        # The prior process may have received a new upstream
                        # cooldown but died before it could persist that deadline.
                        # Do not guess a shorter deadline: require operator review.
                        retry_at = datetime.max.replace(tzinfo=UTC)
                        source.status = "error"
                        source.sync_status = "failed"
                        source.last_error_code = "worker_lease_expired"
                        source.retry_after_at = retry_at
                        source.next_sync_at = retry_at
                        stale_job.last_error = (
                            "Worker lease expired before the upstream retry deadline "
                            "was persisted; operator review required"
                        )
                        stale_job.status = "dead"
                        continue
                if stale_job.attempts >= stale_job.max_attempts:
                    stale_job.status = "dead"
                else:
                    stale_job.status = "retrying"
                    stale_job.available_at = retry_at

            eligible = and_(Job.status.in_(["queued", "retrying"]), Job.available_at <= now)
            job = await session.scalar(
                select(Job)
                .where(eligible)
                .order_by(Job.available_at, Job.created_at)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if job is None:
                return None

            if job.job_type == "github.sync":
                source_id = job.payload.get("source_connection_id")
                if not source_id:
                    job.status = "dead"
                    job.last_error = "GitHub sync job has no source connection id"
                    return None
                try:
                    source_uuid = UUID(str(source_id))
                except (TypeError, ValueError):
                    job.status = "dead"
                    job.last_error = "GitHub sync job has an invalid source connection id"
                    return None
                source = await session.scalar(
                    select(SourceConnection)
                    .where(SourceConnection.id == source_uuid)
                    .with_for_update()
                )
                if source is None:
                    job.status = "dead"
                    job.last_error = "GitHub sync source connection no longer exists"
                    return None
                if source.retry_after_at is not None:
                    retry_deadline = _as_utc(source.retry_after_at)
                    if retry_deadline > now:
                        # Also fence already-queued retries created before a later
                        # upstream response extended the source-level cooldown.
                        job.status = "retrying"
                        job.available_at = retry_deadline
                        job.locked_at = None
                        job.locked_by = None
                        return None
                    source.retry_after_at = None

            job.status = "running"
            job.attempts += 1
            job.locked_at = now
            lease_owner = f"{worker_id}:{uuid4().hex}"
            job.locked_by = lease_owner
            await session.flush()
            return ClaimedJob(
                id=job.id,
                job_type=job.job_type,
                payload=job.payload,
                attempts=job.attempts,
                max_attempts=job.max_attempts,
                lease=JobLease(job_id=job.id, owner=lease_owner),
            )


async def heartbeat_job(session_factory: async_sessionmaker[AsyncSession], lease: JobLease) -> bool:
    async with session_factory() as session:
        async with session.begin():
            result = await session.execute(
                update(Job)
                .where(
                    Job.id == lease.job_id,
                    Job.status == "running",
                    Job.locked_by == lease.owner,
                )
                .values(locked_at=datetime.now(UTC))
            )
            return result.rowcount == 1


async def _heartbeat_loop(
    session_factory: async_sessionmaker[AsyncSession], lease: JobLease
) -> None:
    while True:
        await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)
        if not await heartbeat_job(session_factory, lease):
            raise JobLeaseLostError("Worker no longer owns this job lease")


def retry_delay_seconds(error: Exception, attempts: int) -> int | None:
    if getattr(error, "retryable", True) is False:
        return None
    retry_after = getattr(error, "retry_after_seconds", None)
    if isinstance(retry_after, int):
        return max(1, retry_after)
    if getattr(error, "code", None) == "github_rate_limited":
        return max(60, 60 * (2 ** min(max(0, attempts - 1), 6)))
    return min(300, 2 ** min(attempts, 8))


async def finish_job(
    session_factory: async_sessionmaker[AsyncSession],
    job: ClaimedJob,
    error: Exception | None = None,
) -> bool:
    now = datetime.now(UTC)
    values: dict[str, Any] = {"locked_at": None, "locked_by": None}
    if error is None:
        values.update(status="completed", completed_at=now, last_error=None)
    elif job.attempts >= job.max_attempts or retry_delay_seconds(error, job.attempts) is None:
        values.update(status="dead", last_error=f"{type(error).__name__}: handler failed")
    else:
        delay_seconds = retry_delay_seconds(error, job.attempts)
        assert delay_seconds is not None
        available_at = _retry_deadline(now, delay_seconds)
        values.update(
            status="retrying",
            available_at=available_at,
            last_error=f"{type(error).__name__}: handler failed",
        )

    async with session_factory() as session:
        async with session.begin():
            locked_job = await session.scalar(
                select(Job)
                .where(
                    Job.id == job.id,
                    Job.status == "running",
                    Job.locked_by == job.lease.owner,
                )
                .with_for_update()
            )
            if locked_job is None:
                return False
            if error is not None and job.job_type == "github.sync":
                source_id = job.payload.get("source_connection_id")
                if source_id:
                    source = await session.scalar(
                        select(SourceConnection)
                        .where(SourceConnection.id == UUID(source_id))
                        .with_for_update()
                    )
                    if source is not None:
                        error_code = getattr(error, "code", None)
                        if isinstance(error_code, str):
                            source.sync_status = "failed"
                            source.last_error_code = error_code[:120]
                            if getattr(error, "retryable", True) is False:
                                source.status = "error"
                        retry_after_seconds = getattr(error, "retry_after_seconds", None)
                        if error_code == "github_rate_limited" and isinstance(
                            retry_after_seconds, int
                        ):
                            observed_deadline = _retry_deadline(now, retry_after_seconds)
                            existing_retry_deadline = _as_utc(source.retry_after_at)
                            if (
                                existing_retry_deadline is None
                                or existing_retry_deadline < observed_deadline
                            ):
                                source.retry_after_at = observed_deadline
                            source.sync_status = "failed"
                            source.last_error_code = "github_rate_limited"
                            source.next_sync_at = max(
                                _as_utc(source.next_sync_at) or now,
                                _as_utc(source.retry_after_at) or now,
                            )
                        retry_deadline = _as_utc(source.retry_after_at)
                        if values.get("status") == "retrying" and retry_deadline is not None:
                            available_at = max(available_at, retry_deadline)
                            values["available_at"] = available_at
            result = await session.execute(
                update(Job)
                .where(
                    Job.id == job.id,
                    Job.status == "running",
                    Job.locked_by == job.lease.owner,
                )
                .values(**values)
            )
            return result.rowcount == 1


async def process_one(session_factory: async_sessionmaker[AsyncSession], worker_id: str) -> bool:
    job = await claim_job(session_factory, worker_id)
    if job is None:
        return False

    heartbeat = asyncio.create_task(_heartbeat_loop(session_factory, job.lease))
    handler = HANDLERS.get(job.job_type)
    if handler is None:
        heartbeat.cancel()
        await asyncio.gather(heartbeat, return_exceptions=True)
        error = ValueError(f"No handler registered for job type: {job.job_type}")
        finished = await finish_job(session_factory, job, error)
        if finished:
            logger.error(
                "job_failed",
                job_id=str(job.id),
                job_type=job.job_type,
                error_type=type(error).__name__,
            )
        else:
            logger.warning("job_lease_lost", job_id=str(job.id), job_type=job.job_type)
        return True

    handler_task = asyncio.create_task(handler(job.payload, job.lease))

    async def stop_heartbeat() -> None:
        if not heartbeat.done():
            heartbeat.cancel()
        await asyncio.gather(heartbeat, return_exceptions=True)

    try:
        done, _pending = await asyncio.wait(
            {handler_task, heartbeat}, return_when=asyncio.FIRST_COMPLETED
        )
        if heartbeat in done:
            heartbeat_error = heartbeat.exception()
            if not handler_task.done():
                handler_task.cancel()
            await asyncio.gather(handler_task, return_exceptions=True)
            logger.warning(
                "job_lease_lost",
                job_id=str(job.id),
                job_type=job.job_type,
                error_type=type(heartbeat_error).__name__ if heartbeat_error else None,
            )
            return True
        await handler_task
    except asyncio.CancelledError:
        if not handler_task.done():
            handler_task.cancel()
        await asyncio.gather(handler_task, return_exceptions=True)
        await stop_heartbeat()
        raise
    except Exception as error:
        await stop_heartbeat()
        finished = await finish_job(session_factory, job, error)
        if finished:
            logger.error(
                "job_failed",
                job_id=str(job.id),
                job_type=job.job_type,
                error_type=type(error).__name__,
            )
        else:
            logger.warning("job_lease_lost", job_id=str(job.id), job_type=job.job_type)
    else:
        await stop_heartbeat()
        finished = await finish_job(session_factory, job)
        if finished:
            logger.info("job_completed", job_id=str(job.id), job_type=job.job_type)
        else:
            logger.warning("job_lease_lost", job_id=str(job.id), job_type=job.job_type)
    finally:
        await stop_heartbeat()
    return True


async def run_worker(
    poll_interval: float = 1.0,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    factory = session_factory or get_session_factory()
    worker_id = f"{socket.gethostname()}:{os.getpid()}"
    logger.info("worker_started", worker_id=worker_id, poll_interval=poll_interval)

    async with factory() as session:
        async with session.begin():
            await ensure_configured_github_sources(session)
    last_source_schedule = 0.0
    last_artifact_cleanup = 0.0
    last_goal_refresh: float | None = None
    goal_cursor: UUID | None = None
    collection_cursor: UUID | None = None

    while True:
        now_monotonic = asyncio.get_running_loop().time()
        if last_goal_refresh is None or now_monotonic - last_goal_refresh >= 60:
            try:
                collection = await collect_goal_ci_measurements(
                    factory,
                    now=datetime.now(UTC),
                    cursor=collection_cursor,
                )
                collection_cursor = collection.next_cursor
                if collection.recorded or collection.failed:
                    logger.info(
                        "goal_ci_measurements_collected",
                        checked=collection.checked,
                        recorded=collection.recorded,
                        failed=collection.failed,
                    )
            except Exception as error:
                logger.warning("goal_ci_collection_sweep_failed", error_type=type(error).__name__)
            try:
                sweep = await refresh_active_goals(
                    factory,
                    now=datetime.now(UTC),
                    cursor=goal_cursor,
                )
                goal_cursor = sweep.next_cursor
                if sweep.checked or sweep.failed or sweep.skipped:
                    logger.info(
                        "goal_health_sweep",
                        checked=sweep.checked,
                        degraded=sweep.degraded,
                        skipped=sweep.skipped,
                        failed=sweep.failed,
                    )
            except Exception as error:
                logger.warning("goal_health_sweep_failed", error_type=type(error).__name__)
            last_goal_refresh = now_monotonic
        if now_monotonic - last_artifact_cleanup >= 3_600:
            try:
                await collect_expired_artifact_uploads(factory)
            except Exception as error:
                logger.exception(
                    "artifact_orphan_cleanup_failed",
                    error_type=type(error).__name__,
                )
            last_artifact_cleanup = now_monotonic
        if now_monotonic - last_source_schedule >= 30:
            settings = get_settings()
            allowed_repositories = (
                settings.github_repositories
                if settings.github_token_value
                else settings.github_public_repositories
            )
            if settings.github_token_value or allowed_repositories:
                async with factory() as session:
                    async with session.begin():
                        queued = await queue_due_github_syncs(
                            session,
                            allowed_repositories=allowed_repositories,
                            tenant_id=LOCAL_ORGANIZATION_ID,
                        )
                if queued:
                    logger.info("github_sync_jobs_scheduled", count=len(queued))
            last_source_schedule = now_monotonic
        did_work = await process_one(factory, worker_id)
        if not did_work:
            await asyncio.sleep(max(0.1, poll_interval))
