import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import aeo_worker.runtime as runtime
import pytest
from aeo_github import GitHubAPIError
from aeo_worker.leases import JobLease, JobLeaseLostError
from aeo_worker.runtime import ClaimedJob, _retry_deadline, process_one, retry_delay_seconds


def test_retry_delay_honors_github_retry_after() -> None:
    error = GitHubAPIError(
        status_code=403,
        code="github_rate_limited",
        retry_after_seconds=95,
    )

    assert retry_delay_seconds(error, attempts=1) == 95


def test_retry_delay_preserves_upstream_retry_after_beyond_one_day() -> None:
    error = GitHubAPIError(
        status_code=429,
        code="github_rate_limited",
        retry_after_seconds=200_000,
    )

    assert retry_delay_seconds(error, attempts=1) == 200_000


def test_missing_rate_limit_retry_after_uses_at_least_one_minute() -> None:
    error = GitHubAPIError(status_code=429, code="github_rate_limited")

    assert retry_delay_seconds(error, attempts=1) == 60
    assert retry_delay_seconds(error, attempts=2) >= 60


def test_non_retryable_github_error_dead_letters_without_backoff() -> None:
    error = GitHubAPIError(
        status_code=404,
        code="github_resource_not_found",
    )

    assert retry_delay_seconds(error, attempts=1) is None


def test_generic_errors_keep_bounded_exponential_backoff() -> None:
    assert retry_delay_seconds(RuntimeError("temporary"), attempts=1) == 2
    assert retry_delay_seconds(RuntimeError("temporary"), attempts=12) == 256


def test_retry_deadline_saturates_instead_of_overflowing() -> None:
    assert _retry_deadline(datetime.now(UTC), 10**15) == datetime.max.replace(tzinfo=UTC)


@pytest.mark.asyncio
async def test_process_one_cancels_handler_when_heartbeat_reports_lost_lease(monkeypatch) -> None:
    job_id = uuid4()
    lease = JobLease(job_id=job_id, owner="worker:claim-token")
    job = ClaimedJob(
        id=job_id,
        job_type="test.slow",
        payload={},
        attempts=1,
        max_attempts=5,
        lease=lease,
    )
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def claim(_factory, _worker_id):
        return job

    async def heartbeat(_factory, _lease):
        await started.wait()
        raise JobLeaseLostError("lease replaced")

    async def slow_handler(_payload, _lease):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def unexpected_finish(*_args, **_kwargs):
        raise AssertionError("a worker that lost its lease must not finish the job")

    monkeypatch.setattr(runtime, "claim_job", claim)
    monkeypatch.setattr(runtime, "_heartbeat_loop", heartbeat)
    monkeypatch.setattr(runtime, "finish_job", unexpected_finish)
    monkeypatch.setitem(runtime.HANDLERS, "test.slow", slow_handler)

    assert await process_one(object(), "worker") is True
    assert started.is_set()
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_process_one_cancels_handler_when_worker_task_is_cancelled(monkeypatch) -> None:
    job_id = uuid4()
    job = ClaimedJob(
        id=job_id,
        job_type="test.shutdown",
        payload={},
        attempts=1,
        max_attempts=5,
        lease=JobLease(job_id=job_id, owner="worker:shutdown-token"),
    )
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def claim(_factory, _worker_id):
        return job

    async def heartbeat(_factory, _lease):
        await asyncio.Event().wait()

    async def slow_handler(_payload, _lease):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(runtime, "claim_job", claim)
    monkeypatch.setattr(runtime, "_heartbeat_loop", heartbeat)
    monkeypatch.setitem(runtime.HANDLERS, "test.shutdown", slow_handler)

    processing = asyncio.create_task(process_one(object(), "worker"))
    await started.wait()
    processing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await processing

    assert cancelled.is_set()
