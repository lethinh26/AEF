from types import SimpleNamespace
from uuid import uuid4

import pytest
from aeo_platform.source_jobs import (
    queue_due_github_syncs,
    queue_github_opportunity_analysis,
)
from sqlalchemy.dialects import postgresql


class DummySession:
    def __init__(self, *, sources=None, scalar_results=None):
        self.sources = sources or []
        self.scalar_results = list(scalar_results or [])
        self.added = []
        self.last_statement = None

    async def scalars(self, statement):
        self.last_statement = statement
        return self.sources

    async def scalar(self, _statement):
        return self.scalar_results.pop(0)

    def add(self, item):
        self.added.append(item)


@pytest.mark.asyncio
async def test_sync_scheduler_does_not_enqueue_when_a_retry_is_already_active() -> None:
    source = SimpleNamespace(
        id=uuid4(),
        tenant_id=uuid4(),
        sync_status="failed",
        last_error_code="github_rate_limited",
        retry_after_at=None,
    )
    active_job = SimpleNamespace(status="retrying")
    session = DummySession(sources=[source], scalar_results=[active_job])

    queued = await queue_due_github_syncs(session)

    assert queued == []
    assert source.sync_status == "queued"
    assert session.added == []


@pytest.mark.asyncio
async def test_sync_scheduler_recovers_a_running_source_without_an_active_job() -> None:
    source = SimpleNamespace(
        id=uuid4(),
        tenant_id=uuid4(),
        sync_status="running",
        last_error_code="worker_lease_expired",
        retry_after_at=None,
    )
    session = DummySession(sources=[source], scalar_results=[None])

    queued = await queue_due_github_syncs(session)

    assert queued == [source.id]
    assert source.sync_status == "queued"
    assert source.last_error_code is None
    assert len(session.added) == 1


@pytest.mark.asyncio
async def test_sync_scheduler_enqueues_when_no_active_job_exists() -> None:
    source = SimpleNamespace(
        id=uuid4(),
        tenant_id=uuid4(),
        sync_status="idle",
        last_error_code=None,
        retry_after_at=None,
    )
    session = DummySession(sources=[source], scalar_results=[None])

    queued = await queue_due_github_syncs(session)

    assert queued == [source.id]
    assert source.sync_status == "queued"
    assert len(session.added) == 1
    assert session.added[0].job_type == "github.sync"
    assert session.added[0].payload == {"source_connection_id": str(source.id)}


@pytest.mark.asyncio
async def test_forced_sync_still_filters_future_upstream_retry_deadlines() -> None:
    session = DummySession(sources=[], scalar_results=[])

    await queue_due_github_syncs(session, force=True)

    statement = session.last_statement
    compiled = str(statement.compile(dialect=postgresql.dialect()))
    assert "world.source_connections.retry_after_at IS NULL" in compiled
    assert "world.source_connections.retry_after_at <=" in compiled
    assert "world.source_connections.next_sync_at <=" not in compiled


@pytest.mark.asyncio
async def test_analysis_queue_skips_an_existing_active_job() -> None:
    source = SimpleNamespace(id=uuid4(), tenant_id=uuid4(), status="active")
    active_job = SimpleNamespace(status="running")
    session = DummySession(scalar_results=[source, active_job])

    queued = await queue_github_opportunity_analysis(session, source.id)

    assert queued is None
    assert session.added == []


@pytest.mark.asyncio
async def test_analysis_queue_creates_one_job_when_none_is_active() -> None:
    source = SimpleNamespace(id=uuid4(), tenant_id=uuid4(), status="active")
    session = DummySession(scalar_results=[source, None])

    queued = await queue_github_opportunity_analysis(session, source.id)

    assert queued is not None
    assert len(session.added) == 1
    assert session.added[0].id == queued
    assert session.added[0].job_type == "opportunity.analyze_github"
