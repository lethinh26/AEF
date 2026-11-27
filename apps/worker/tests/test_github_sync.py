import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from aeo_worker.github_sync import (
    _await_completion_despite_cancellation,
    _mark_source_failed,
    _persist_source_retry_deadline,
    _retry_deadline,
    upload_reserved_artifacts,
)


class DummySession:
    def __init__(self, source):
        self.source = source

    @asynccontextmanager
    async def begin(self):
        yield

    async def scalar(self, _statement):
        return self.source


class DummySessionFactory:
    def __init__(self, source):
        self.session = DummySession(source)

    def __call__(self):
        return self

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *_args):
        return None


@pytest.mark.asyncio
async def test_non_retryable_source_failure_requires_manual_reactivation(monkeypatch) -> None:
    existing_deadline = datetime.now(UTC) + timedelta(hours=3)
    source = SimpleNamespace(
        status="active",
        sync_status="running",
        last_error_code=None,
        next_sync_at=None,
        retry_after_at=existing_deadline,
    )
    monkeypatch.setattr(
        "aeo_worker.github_sync.get_session_factory", lambda: DummySessionFactory(source)
    )

    await _mark_source_failed(uuid4(), "github_permission_denied", terminal=True)

    assert source.status == "error"
    assert source.sync_status == "failed"
    assert source.last_error_code == "github_permission_denied"
    assert source.next_sync_at >= existing_deadline


@pytest.mark.asyncio
async def test_retryable_source_failure_remains_scheduled(monkeypatch) -> None:
    source = SimpleNamespace(
        status="active",
        sync_status="running",
        last_error_code=None,
        next_sync_at=None,
        retry_after_at=None,
    )
    monkeypatch.setattr(
        "aeo_worker.github_sync.get_session_factory", lambda: DummySessionFactory(source)
    )

    await _mark_source_failed(uuid4(), "github_upstream_unavailable")

    assert source.status == "active"
    assert source.sync_status == "failed"
    assert source.last_error_code == "github_upstream_unavailable"


@pytest.mark.asyncio
async def test_rate_limit_source_failure_persists_upstream_retry_deadline(monkeypatch) -> None:
    source = SimpleNamespace(
        status="active",
        sync_status="running",
        last_error_code=None,
        next_sync_at=datetime.now(UTC),
        retry_after_at=None,
    )
    monkeypatch.setattr(
        "aeo_worker.github_sync.get_session_factory", lambda: DummySessionFactory(source)
    )

    before = datetime.now(UTC)
    await _mark_source_failed(
        uuid4(), "github_rate_limited", retry_after_seconds=200_000
    )

    assert source.retry_after_at is not None
    assert source.retry_after_at >= before + timedelta(seconds=200_000)
    assert source.next_sync_at >= source.retry_after_at


@pytest.mark.asyncio
async def test_rate_limit_source_failure_never_shortens_existing_retry_deadline(monkeypatch) -> None:
    existing_deadline = datetime.now(UTC) + timedelta(hours=3)
    source = SimpleNamespace(
        status="active",
        sync_status="running",
        last_error_code=None,
        next_sync_at=datetime.now(UTC),
        retry_after_at=existing_deadline,
    )
    monkeypatch.setattr(
        "aeo_worker.github_sync.get_session_factory", lambda: DummySessionFactory(source)
    )

    await _mark_source_failed(uuid4(), "github_rate_limited", retry_after_seconds=60)

    assert source.retry_after_at == existing_deadline
    assert source.next_sync_at >= existing_deadline


@pytest.mark.asyncio
async def test_retry_deadline_saturates_for_unrepresentable_upstream_delay(monkeypatch) -> None:
    source = SimpleNamespace(
        status="active",
        sync_status="running",
        last_error_code=None,
        next_sync_at=None,
        retry_after_at=None,
    )
    monkeypatch.setattr(
        "aeo_worker.github_sync.get_session_factory", lambda: DummySessionFactory(source)
    )

    await _mark_source_failed(uuid4(), "github_rate_limited", retry_after_seconds=10**15)

    maximum_deadline = datetime.max.replace(tzinfo=UTC)
    assert source.retry_after_at == maximum_deadline
    assert source.next_sync_at == maximum_deadline


@pytest.mark.asyncio
async def test_retry_deadline_can_be_persisted_without_a_current_job_lease(monkeypatch) -> None:
    source = SimpleNamespace(
        next_sync_at=None,
        retry_after_at=None,
    )
    monkeypatch.setattr(
        "aeo_worker.github_sync.get_session_factory", lambda: DummySessionFactory(source)
    )

    await _persist_source_retry_deadline(uuid4(), 180)

    assert source.retry_after_at is not None
    assert source.retry_after_at >= datetime.now(UTC) + timedelta(seconds=179)
    assert source.next_sync_at == source.retry_after_at


@pytest.mark.asyncio
async def test_persisted_retry_deadline_never_shortens_a_later_existing_deadline(monkeypatch) -> None:
    existing_deadline = datetime.now(UTC) + timedelta(hours=3)
    source = SimpleNamespace(
        next_sync_at=datetime.now(UTC),
        retry_after_at=existing_deadline,
    )
    monkeypatch.setattr(
        "aeo_worker.github_sync.get_session_factory", lambda: DummySessionFactory(source)
    )

    await _persist_source_retry_deadline(uuid4(), 180)

    assert source.retry_after_at == existing_deadline
    assert source.next_sync_at >= existing_deadline


def test_retry_deadline_helper_saturates_at_python_datetime_max() -> None:
    assert _retry_deadline(datetime.now(UTC), 10**15) == datetime.max.replace(tzinfo=UTC)


@pytest.mark.asyncio
async def test_cancellation_remains_primary_when_protected_operation_also_fails() -> None:
    started = asyncio.Event()
    finish = asyncio.Event()

    async def failing_operation() -> None:
        started.set()
        await finish.wait()
        raise RuntimeError("persistence failed")

    protected = asyncio.create_task(
        _await_completion_despite_cancellation(failing_operation())
    )
    await started.wait()
    protected.cancel()
    await asyncio.sleep(0)
    protected.cancel()
    await asyncio.sleep(0)
    finish.set()

    with pytest.raises(asyncio.CancelledError):
        await protected


@pytest.mark.asyncio
async def test_partial_artifact_upload_waits_for_all_siblings_before_failing() -> None:
    payloads = {
        "github/example/repo/observations/aa/succeeded.json": b"ok",
        "github/example/repo/observations/bb/failed.json": b"fail",
    }

    class RecordingStore:
        def __init__(self):
            self.uploaded = []

        async def put_bytes(self, key, _body, *, content_type, sha256):
            self.uploaded.append((key, content_type, sha256))
            if key.endswith("/failed.json"):
                raise RuntimeError("simulated object-store failure")

    class UploadSession:
        @asynccontextmanager
        async def begin(self):
            yield

        async def scalars(self, _statement):
            return [SimpleNamespace(storage_key=key) for key in payloads]

    class UploadSessionFactory:
        async def __aenter__(self):
            return UploadSession()

        async def __aexit__(self, *_args):
            return None

        def __call__(self):
            return self

    store = RecordingStore()
    with pytest.raises(RuntimeError, match="simulated object-store failure"):
        await upload_reserved_artifacts(
            store,
            payloads,
            session_factory=UploadSessionFactory(),
        )

    assert {item[0] for item in store.uploaded} == {
        "github/example/repo/observations/aa/succeeded.json",
        "github/example/repo/observations/bb/failed.json",
    }
