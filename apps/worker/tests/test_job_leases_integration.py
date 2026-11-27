import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from aeo_github import GitHubAPIError
from aeo_platform.models import Asset, Job, Organization, SourceConnection
from aeo_worker.leases import JobLease, JobLeaseLostError, assert_job_lease
from aeo_worker.runtime import ClaimedJob, claim_job, finish_job, heartbeat_job
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DATABASE_URL = os.getenv("AEO_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    DATABASE_URL is None,
    reason="Set AEO_TEST_DATABASE_URL to run PostgreSQL integration tests",
)


@pytest.mark.asyncio
async def test_replaced_job_lease_fences_old_worker_and_heartbeat() -> None:
    engine = create_async_engine(DATABASE_URL)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    tenant_id = uuid4()
    job_id = uuid4()
    now = datetime.now(UTC)
    old_lease = JobLease(job_id=job_id, owner="worker:old-claim")

    try:
        async with session_factory() as session:
            async with session.begin():
                session.add(
                    Organization(
                        id=tenant_id,
                        slug=f"job-lease-{tenant_id.hex}",
                        name="Job Lease Integration Test",
                    )
                )
                await session.flush()
                session.add(
                    Job(
                        id=job_id,
                        tenant_id=tenant_id,
                        job_type="test.lease",
                        payload={},
                        status="running",
                        attempts=1,
                        max_attempts=5,
                        available_at=now,
                        locked_at=now,
                        locked_by=old_lease.owner,
                    )
                )

        async with session_factory() as session:
            async with session.begin():
                await assert_job_lease(session, old_lease)

        async with session_factory() as session:
            async with session.begin():
                await session.execute(
                    update(Job)
                    .where(Job.id == job_id)
                    .values(locked_by="worker:new-claim", locked_at=datetime.now(UTC))
                )

        async with session_factory() as session:
            async with session.begin():
                with pytest.raises(JobLeaseLostError):
                    await assert_job_lease(session, old_lease)

        assert await heartbeat_job(session_factory, old_lease) is False
    finally:
        async with session_factory() as session:
            async with session.begin():
                await session.execute(delete(Job).where(Job.id == job_id))
                await session.execute(delete(Organization).where(Organization.id == tenant_id))
        await engine.dispose()


@pytest.mark.asyncio
async def test_expired_sync_job_reclaim_preserves_source_retry_deadline() -> None:
    engine = create_async_engine(DATABASE_URL)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    tenant_id = uuid4()
    asset_id = uuid4()
    source_id = uuid4()
    job_id = uuid4()
    now = datetime.now(UTC)
    retry_deadline = now + timedelta(hours=2)

    try:
        async with session_factory() as session:
            async with session.begin():
                session.add(
                    Organization(
                        id=tenant_id,
                        slug=f"retry-deadline-{tenant_id.hex}",
                        name="Retry Deadline Integration Test",
                    )
                )
                await session.flush()
                session.add(
                    Asset(
                        id=asset_id,
                        tenant_id=tenant_id,
                        asset_type="repository",
                        name="Retry Deadline Fixture",
                        canonical_ref=f"https://github.com/retry-deadline/{tenant_id.hex}",
                        metadata_json={"provider": "github"},
                    )
                )
                await session.flush()
                session.add(
                    SourceConnection(
                        id=source_id,
                        tenant_id=tenant_id,
                        asset_id=asset_id,
                        provider="github",
                        external_id="retry-deadline/repository",
                        canonical_url="https://github.com/retry-deadline/repository",
                        access_mode="read_only",
                        status="active",
                        sync_status="running",
                        sync_interval_seconds=900,
                        next_sync_at=now,
                        retry_after_at=retry_deadline,
                    )
                )
                session.add(
                    Job(
                        id=job_id,
                        tenant_id=tenant_id,
                        job_type="github.sync",
                        payload={"source_connection_id": str(source_id)},
                        status="running",
                        attempts=1,
                        max_attempts=5,
                        available_at=now - timedelta(minutes=6),
                        locked_at=now - timedelta(minutes=6),
                        locked_by="worker:expired-claim",
                    )
                )

        assert await claim_job(session_factory, "worker:replacement") is None

        async with session_factory() as session:
            job = await session.get(Job, job_id)
            source = await session.get(SourceConnection, source_id)
            assert job is not None
            assert job.status == "retrying"
            assert job.available_at == retry_deadline
            assert source is not None
            assert source.sync_status == "failed"
            assert source.next_sync_at == retry_deadline
            assert source.retry_after_at == retry_deadline
    finally:
        async with session_factory() as session:
            async with session.begin():
                await session.execute(delete(Job).where(Job.id == job_id))
                await session.execute(delete(SourceConnection).where(SourceConnection.id == source_id))
                await session.execute(delete(Asset).where(Asset.id == asset_id))
                await session.execute(delete(Organization).where(Organization.id == tenant_id))
        await engine.dispose()


@pytest.mark.asyncio
async def test_expired_sync_job_without_known_deadline_fails_closed_for_operator_retry() -> None:
    engine = create_async_engine(DATABASE_URL)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    tenant_id = uuid4()
    asset_id = uuid4()
    source_id = uuid4()
    job_id = uuid4()
    now = datetime.now(UTC)

    try:
        async with session_factory() as session:
            async with session.begin():
                session.add(
                    Organization(
                        id=tenant_id,
                        slug=f"unknown-retry-deadline-{tenant_id.hex}",
                        name="Unknown Retry Deadline Integration Test",
                    )
                )
                await session.flush()
                session.add(
                    Asset(
                        id=asset_id,
                        tenant_id=tenant_id,
                        asset_type="repository",
                        name="Unknown Retry Deadline Fixture",
                        canonical_ref=f"https://github.com/unknown-retry/{tenant_id.hex}",
                        metadata_json={"provider": "github"},
                    )
                )
                await session.flush()
                session.add(
                    SourceConnection(
                        id=source_id,
                        tenant_id=tenant_id,
                        asset_id=asset_id,
                        provider="github",
                        external_id="unknown-retry/repository",
                        canonical_url="https://github.com/unknown-retry/repository",
                        access_mode="read_only",
                        status="active",
                        sync_status="running",
                        sync_interval_seconds=900,
                        next_sync_at=now,
                        retry_after_at=None,
                    )
                )
                session.add(
                    Job(
                        id=job_id,
                        tenant_id=tenant_id,
                        job_type="github.sync",
                        payload={"source_connection_id": str(source_id)},
                        status="running",
                        attempts=1,
                        max_attempts=5,
                        available_at=now - timedelta(minutes=6),
                        locked_at=now - timedelta(minutes=6),
                        locked_by="worker:unknown-deadline",
                    )
                )

        assert await claim_job(session_factory, "worker:replacement") is None

        async with session_factory() as session:
            job = await session.get(Job, job_id)
            source = await session.get(SourceConnection, source_id)
            assert job is not None
            assert source is not None
            assert job.status == "dead"
            assert source.status == "error"
            assert source.sync_status == "failed"
            assert source.last_error_code == "worker_lease_expired"
            assert job.available_at < datetime.max.replace(tzinfo=UTC)
            assert source.retry_after_at.replace(tzinfo=UTC) == datetime.max.replace(tzinfo=UTC)
            assert source.next_sync_at.replace(tzinfo=UTC) == datetime.max.replace(tzinfo=UTC)
    finally:
        async with session_factory() as session:
            async with session.begin():
                await session.execute(delete(Job).where(Job.id == job_id))
                await session.execute(delete(SourceConnection).where(SourceConnection.id == source_id))
                await session.execute(delete(Asset).where(Asset.id == asset_id))
                await session.execute(delete(Organization).where(Organization.id == tenant_id))
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("sync_started_after_deadline", [False, True])
async def test_expired_known_deadline_only_fails_closed_for_a_later_incomplete_sync(
    sync_started_after_deadline: bool,
) -> None:
    engine = create_async_engine(DATABASE_URL)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    tenant_id = uuid4()
    asset_id = uuid4()
    source_id = uuid4()
    job_id = uuid4()
    now = datetime.now(UTC)
    retry_deadline = now - timedelta(minutes=10)
    if sync_started_after_deadline:
        last_sync_started_at = now - timedelta(minutes=4)
        last_sync_completed_at = now - timedelta(hours=1)
    else:
        last_sync_started_at = retry_deadline - timedelta(minutes=2)
        last_sync_completed_at = retry_deadline - timedelta(minutes=1)

    try:
        async with session_factory() as session:
            async with session.begin():
                session.add(
                    Organization(
                        id=tenant_id,
                        slug=f"expired-retry-deadline-{tenant_id.hex}",
                        name="Expired Retry Deadline Integration Test",
                    )
                )
                await session.flush()
                session.add(
                    Asset(
                        id=asset_id,
                        tenant_id=tenant_id,
                        asset_type="repository",
                        name="Expired Retry Deadline Fixture",
                        canonical_ref=f"https://github.com/expired-retry/{tenant_id.hex}",
                        metadata_json={"provider": "github"},
                    )
                )
                await session.flush()
                session.add(
                    SourceConnection(
                        id=source_id,
                        tenant_id=tenant_id,
                        asset_id=asset_id,
                        provider="github",
                        external_id="expired-retry/repository",
                        canonical_url="https://github.com/expired-retry/repository",
                        access_mode="read_only",
                        status="active",
                        sync_status="running",
                        sync_interval_seconds=900,
                        last_sync_started_at=last_sync_started_at,
                        last_sync_completed_at=last_sync_completed_at,
                        next_sync_at=retry_deadline,
                        retry_after_at=retry_deadline,
                    )
                )
                session.add(
                    Job(
                        id=job_id,
                        tenant_id=tenant_id,
                        job_type="github.sync",
                        payload={"source_connection_id": str(source_id)},
                        status="running",
                        attempts=1,
                        max_attempts=5,
                        available_at=now - timedelta(minutes=6),
                        locked_at=now - timedelta(minutes=6),
                        locked_by="worker:expired-known-deadline",
                    )
                )

        claimed = await claim_job(session_factory, "worker:replacement")

        async with session_factory() as session:
            job = await session.get(Job, job_id)
            source = await session.get(SourceConnection, source_id)
            assert job is not None and source is not None
            if sync_started_after_deadline:
                assert claimed is None
                assert job.status == "dead"
                assert source.status == "error"
                assert source.last_error_code == "worker_lease_expired"
                assert source.retry_after_at.replace(tzinfo=UTC) == datetime.max.replace(tzinfo=UTC)
            else:
                assert claimed is not None
                assert claimed.id == job_id
                assert job.status == "running"
                assert job.attempts == 2
                assert source.retry_after_at is None
                assert source.status == "active"
    finally:
        async with session_factory() as session:
            async with session.begin():
                await session.execute(delete(Job).where(Job.id == job_id))
                await session.execute(delete(SourceConnection).where(SourceConnection.id == source_id))
                await session.execute(delete(Asset).where(Asset.id == asset_id))
                await session.execute(delete(Organization).where(Organization.id == tenant_id))
        await engine.dispose()


@pytest.mark.asyncio
async def test_expired_github_job_with_missing_source_is_dead_lettered() -> None:
    engine = create_async_engine(DATABASE_URL)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    tenant_id = uuid4()
    source_id = uuid4()
    job_id = uuid4()
    now = datetime.now(UTC)

    try:
        async with session_factory() as session:
            async with session.begin():
                session.add(
                    Organization(
                        id=tenant_id,
                        slug=f"missing-sync-source-{tenant_id.hex}",
                        name="Missing Sync Source Integration Test",
                    )
                )
                await session.flush()
                session.add(
                    Job(
                        id=job_id,
                        tenant_id=tenant_id,
                        job_type="github.sync",
                        payload={"source_connection_id": str(source_id)},
                        status="running",
                        attempts=1,
                        max_attempts=5,
                        available_at=now - timedelta(minutes=6),
                        locked_at=now - timedelta(minutes=6),
                        locked_by="worker:missing-sync-source",
                    )
                )

        assert await claim_job(session_factory, "worker:replacement") is None

        async with session_factory() as session:
            job = await session.get(Job, job_id)
            assert job is not None
            assert job.status == "dead"
            assert job.locked_at is None
            assert job.locked_by is None
            assert "no longer exists" in job.last_error
    finally:
        async with session_factory() as session:
            async with session.begin():
                await session.execute(delete(Job).where(Job.id == job_id))
                await session.execute(delete(Organization).where(Organization.id == tenant_id))
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("source_reference", ["missing", "invalid", "orphan"])
async def test_queued_github_job_with_invalid_source_reference_is_dead_lettered(
    source_reference: str,
) -> None:
    engine = create_async_engine(DATABASE_URL)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    tenant_id = uuid4()
    job_id = uuid4()
    now = datetime.now(UTC)
    payload = (
        {}
        if source_reference == "missing"
        else {
            "source_connection_id": (
                "not-a-uuid" if source_reference == "invalid" else str(uuid4())
            )
        }
    )
    expected_error = {
        "missing": "no source connection id",
        "invalid": "invalid source connection id",
        "orphan": "no longer exists",
    }[source_reference]

    try:
        async with session_factory() as session:
            async with session.begin():
                session.add(
                    Organization(
                        id=tenant_id,
                        slug=f"invalid-queued-source-{tenant_id.hex}",
                        name="Invalid Queued Source Integration Test",
                    )
                )
                await session.flush()
                session.add(
                    Job(
                        id=job_id,
                        tenant_id=tenant_id,
                        job_type="github.sync",
                        payload=payload,
                        status="queued",
                        attempts=0,
                        max_attempts=5,
                        available_at=now,
                    )
                )

        assert await claim_job(session_factory, "worker:invalid-source") is None

        async with session_factory() as session:
            job = await session.get(Job, job_id)
            assert job is not None
            assert job.status == "dead"
            assert job.attempts == 0
            assert expected_error in job.last_error
    finally:
        async with session_factory() as session:
            async with session.begin():
                await session.execute(delete(Job).where(Job.id == job_id))
                await session.execute(delete(Organization).where(Organization.id == tenant_id))
        await engine.dispose()


@pytest.mark.asyncio
async def test_existing_github_sync_retry_cannot_run_before_source_cooldown() -> None:
    engine = create_async_engine(DATABASE_URL)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    tenant_id = uuid4()
    asset_id = uuid4()
    source_id = uuid4()
    job_id = uuid4()
    now = datetime.now(UTC)
    retry_deadline = now + timedelta(hours=2)

    try:
        async with session_factory() as session:
            async with session.begin():
                session.add(
                    Organization(
                        id=tenant_id,
                        slug=f"retry-cooldown-{tenant_id.hex}",
                        name="Retry Cooldown Integration Test",
                    )
                )
                await session.flush()
                session.add(
                    Asset(
                        id=asset_id,
                        tenant_id=tenant_id,
                        asset_type="repository",
                        name="Retry Cooldown Fixture",
                        canonical_ref=f"https://github.com/retry-cooldown/{tenant_id.hex}",
                        metadata_json={"provider": "github"},
                    )
                )
                await session.flush()
                session.add(
                    SourceConnection(
                        id=source_id,
                        tenant_id=tenant_id,
                        asset_id=asset_id,
                        provider="github",
                        external_id="retry-cooldown/repository",
                        canonical_url="https://github.com/retry-cooldown/repository",
                        access_mode="read_only",
                        status="active",
                        sync_status="failed",
                        sync_interval_seconds=900,
                        next_sync_at=now,
                        retry_after_at=retry_deadline,
                    )
                )
                session.add(
                    Job(
                        id=job_id,
                        tenant_id=tenant_id,
                        job_type="github.sync",
                        payload={"source_connection_id": str(source_id)},
                        status="retrying",
                        attempts=1,
                        max_attempts=5,
                        available_at=now - timedelta(minutes=1),
                    )
                )

        assert await claim_job(session_factory, "worker:cooldown-check") is None

        async with session_factory() as session:
            job = await session.get(Job, job_id)
            assert job is not None
            assert job.status == "retrying"
            assert job.available_at == retry_deadline
            assert job.attempts == 1
            assert job.locked_by is None
    finally:
        async with session_factory() as session:
            async with session.begin():
                await session.execute(delete(Job).where(Job.id == job_id))
                await session.execute(delete(SourceConnection).where(SourceConnection.id == source_id))
                await session.execute(delete(Asset).where(Asset.id == asset_id))
                await session.execute(delete(Organization).where(Organization.id == tenant_id))
        await engine.dispose()


@pytest.mark.asyncio
async def test_finish_job_clamps_retry_to_existing_source_cooldown() -> None:
    engine = create_async_engine(DATABASE_URL)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    tenant_id = uuid4()
    asset_id = uuid4()
    source_id = uuid4()
    job_id = uuid4()
    now = datetime.now(UTC)
    retry_deadline = now + timedelta(hours=2)
    lease = JobLease(job_id=job_id, owner="worker:retry-cooldown-owner")
    claimed = ClaimedJob(
        id=job_id,
        job_type="github.sync",
        payload={"source_connection_id": str(source_id)},
        attempts=1,
        max_attempts=5,
        lease=lease,
    )

    try:
        async with session_factory() as session:
            async with session.begin():
                session.add(
                    Organization(
                        id=tenant_id,
                        slug=f"finish-retry-cooldown-{tenant_id.hex}",
                        name="Finish Retry Cooldown Integration Test",
                    )
                )
                await session.flush()
                session.add(
                    Asset(
                        id=asset_id,
                        tenant_id=tenant_id,
                        asset_type="repository",
                        name="Finish Retry Cooldown Fixture",
                        canonical_ref=f"https://github.com/finish-retry-cooldown/{tenant_id.hex}",
                        metadata_json={"provider": "github"},
                    )
                )
                await session.flush()
                session.add(
                    SourceConnection(
                        id=source_id,
                        tenant_id=tenant_id,
                        asset_id=asset_id,
                        provider="github",
                        external_id="finish-retry-cooldown/repository",
                        canonical_url="https://github.com/finish-retry-cooldown/repository",
                        access_mode="read_only",
                        status="active",
                        sync_status="failed",
                        sync_interval_seconds=900,
                        next_sync_at=now,
                        retry_after_at=retry_deadline,
                    )
                )
                session.add(
                    Job(
                        id=job_id,
                        tenant_id=tenant_id,
                        job_type="github.sync",
                        payload={"source_connection_id": str(source_id)},
                        status="running",
                        attempts=1,
                        max_attempts=5,
                        available_at=now,
                        locked_at=now,
                        locked_by=lease.owner,
                    )
                )

        error = GitHubAPIError(
            status_code=429,
            code="github_rate_limited",
            retry_after_seconds=60,
        )
        assert await finish_job(session_factory, claimed, error) is True

        async with session_factory() as session:
            job = await session.get(Job, job_id)
            assert job is not None
            assert job.status == "retrying"
            assert job.available_at == retry_deadline
    finally:
        async with session_factory() as session:
            async with session.begin():
                await session.execute(delete(Job).where(Job.id == job_id))
                await session.execute(delete(SourceConnection).where(SourceConnection.id == source_id))
                await session.execute(delete(Asset).where(Asset.id == asset_id))
                await session.execute(delete(Organization).where(Organization.id == tenant_id))
        await engine.dispose()


@pytest.mark.asyncio
async def test_finish_job_persists_rate_limit_deadline_as_a_fallback() -> None:
    engine = create_async_engine(DATABASE_URL)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    tenant_id = uuid4()
    asset_id = uuid4()
    source_id = uuid4()
    job_id = uuid4()
    now = datetime.now(UTC)
    lease = JobLease(job_id=job_id, owner="worker:retry-fallback-owner")
    claimed = ClaimedJob(
        id=job_id,
        job_type="github.sync",
        payload={"source_connection_id": str(source_id)},
        attempts=1,
        max_attempts=5,
        lease=lease,
    )

    try:
        async with session_factory() as session:
            async with session.begin():
                session.add(
                    Organization(
                        id=tenant_id,
                        slug=f"finish-retry-fallback-{tenant_id.hex}",
                        name="Finish Retry Fallback Integration Test",
                    )
                )
                await session.flush()
                session.add(
                    Asset(
                        id=asset_id,
                        tenant_id=tenant_id,
                        asset_type="repository",
                        name="Finish Retry Fallback Fixture",
                        canonical_ref=f"https://github.com/finish-retry-fallback/{tenant_id.hex}",
                        metadata_json={"provider": "github"},
                    )
                )
                await session.flush()
                session.add(
                    SourceConnection(
                        id=source_id,
                        tenant_id=tenant_id,
                        asset_id=asset_id,
                        provider="github",
                        external_id="finish-retry-fallback/repository",
                        canonical_url="https://github.com/finish-retry-fallback/repository",
                        access_mode="read_only",
                        status="active",
                        sync_status="running",
                        sync_interval_seconds=900,
                        next_sync_at=now,
                        retry_after_at=None,
                    )
                )
                session.add(
                    Job(
                        id=job_id,
                        tenant_id=tenant_id,
                        job_type="github.sync",
                        payload={"source_connection_id": str(source_id)},
                        status="running",
                        attempts=1,
                        max_attempts=5,
                        available_at=now,
                        locked_at=now,
                        locked_by=lease.owner,
                    )
                )

        error = GitHubAPIError(
            status_code=429,
            code="github_rate_limited",
            retry_after_seconds=200_000,
        )
        assert await finish_job(session_factory, claimed, error) is True

        async with session_factory() as session:
            job = await session.get(Job, job_id)
            source = await session.get(SourceConnection, source_id)
            assert job is not None and source is not None
            assert job.status == "retrying"
            assert job.available_at >= now + timedelta(seconds=199_999)
            assert source.retry_after_at == job.available_at
            assert source.next_sync_at == job.available_at
            assert source.sync_status == "failed"
            assert source.last_error_code == "github_rate_limited"
    finally:
        async with session_factory() as session:
            async with session.begin():
                await session.execute(delete(Job).where(Job.id == job_id))
                await session.execute(delete(SourceConnection).where(SourceConnection.id == source_id))
                await session.execute(delete(Asset).where(Asset.id == asset_id))
                await session.execute(delete(Organization).where(Organization.id == tenant_id))
        await engine.dispose()
