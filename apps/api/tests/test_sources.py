import hashlib
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from aeo_api.main import create_app
from aeo_api.routes.sources import _has_unknown_retry_deadline, get_observation, list_sources
from aeo_platform.db import get_session
from fastapi import HTTPException


@pytest.mark.asyncio
async def test_sources_api_exposes_persisted_github_retry_deadline(monkeypatch) -> None:
    retry_after_at = datetime.now(UTC) + timedelta(minutes=5)
    connection = SimpleNamespace(
        id=uuid4(),
        provider="github",
        external_id="lethinh26/Clucky",
        canonical_url="https://github.com/lethinh26/Clucky",
        access_mode="read_only",
        status="active",
        sync_status="failed",
        sync_interval_seconds=900,
        last_sync_started_at=None,
        last_sync_completed_at=None,
        last_observation_at=None,
        next_sync_at=retry_after_at,
        retry_after_at=retry_after_at,
        last_error_code="github_rate_limited",
    )
    asset = SimpleNamespace(name="Clucky")

    class DummySession:
        @asynccontextmanager
        async def begin(self):
            yield

        async def execute(self, _statement):
            return [(connection, asset)]

    async def configured_sources(_session):
        return [connection]

    monkeypatch.setattr("aeo_api.routes.sources.ensure_configured_github_sources", configured_sources)
    monkeypatch.setattr(
        "aeo_api.routes.sources.get_settings",
        lambda: SimpleNamespace(
            github_token_value="configured",
            github_public_repositories=["lethinh26/Clucky"],
            github_repositories=["lethinh26/Clucky", "lethinh26/Llms-System"],
            github_sync_interval_seconds=900,
        ),
    )

    result = await list_sources(DummySession())

    assert result["local_observer"] is True
    assert result["repositories"][0]["retry_after_at"] == retry_after_at


@pytest.mark.asyncio
async def test_github_sync_queues_public_sources_without_private_token(
    monkeypatch, local_observer
) -> None:
    class DummySession:
        @asynccontextmanager
        async def begin(self):
            yield

    async def unused_session():
        yield DummySession()

    public_source = SimpleNamespace(
        external_id="lethinh26/Clucky",
        status="error",
        sync_status="failed",
        next_sync_at=None,
        retry_after_at=datetime.max,
        last_error_code="worker_lease_expired",
    )
    private_source = SimpleNamespace(
        external_id="lethinh26/Llms-System",
        status="active",
        sync_status="idle",
        next_sync_at=None,
        last_error_code=None,
    )

    async def configured_sources(_session):
        return [public_source, private_source]

    async def queue_sources(_session, *, force, allowed_repositories, tenant_id):
        from aeo_platform.bootstrap import LOCAL_ORGANIZATION_ID

        assert tenant_id == LOCAL_ORGANIZATION_ID
        assert force is True
        assert allowed_repositories == ["lethinh26/Clucky"]
        assert public_source.status == "active"
        assert public_source.sync_status == "failed"
        assert public_source.last_error_code is None
        assert public_source.retry_after_at is None
        assert public_source.next_sync_at is not None
        assert private_source.status == "active"
        return [uuid4()]

    async def claim_idempotency(*_args, **_kwargs):
        return SimpleNamespace(response_body=None), None

    monkeypatch.setattr("aeo_api.routes.sources.claim_idempotency_key", claim_idempotency)
    monkeypatch.setattr("aeo_api.routes.sources.complete_idempotency", lambda *_args, **_kwargs: None)

    monkeypatch.setattr(
        "aeo_api.routes.sources.get_settings",
        lambda: SimpleNamespace(
            github_token_value=None,
            github_public_repositories=["lethinh26/Clucky"],
            github_repositories=["lethinh26/Clucky", "lethinh26/Llms-System"],
        ),
    )
    monkeypatch.setattr("aeo_api.routes.sources.ensure_configured_github_sources", configured_sources)
    monkeypatch.setattr("aeo_api.routes.sources.queue_due_github_syncs", queue_sources)
    application = create_app()
    application.dependency_overrides[get_session] = unused_session
    transport = httpx.ASGITransport(app=application)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/v1/sources/github/sync",
            headers={"Idempotency-Key": "test-sync-1"},
        )

    assert response.status_code == 202
    assert response.json()["queued"] == 1
    assert response.json()["requires_credential"] == ["lethinh26/Llms-System"]


def test_primary_rate_limit_without_reset_requires_manual_retry() -> None:
    source = SimpleNamespace(
        status="error",
        last_error_code="github_rate_limited",
        retry_after_at=None,
    )
    assert _has_unknown_retry_deadline(source) is True


def test_unknown_worker_deadline_accepts_timezone_naive_database_value() -> None:
    source = SimpleNamespace(
        status="error",
        last_error_code="worker_lease_expired",
        retry_after_at=datetime.max,
    )
    assert _has_unknown_retry_deadline(source) is True


@pytest.mark.asyncio
async def test_observation_payload_is_returned_only_after_digest_verification(monkeypatch) -> None:
    payload_bytes = b'{"kind":"commit","sha":"abc123"}'
    observation = SimpleNamespace(
        id=uuid4(),
        tenant_id=uuid4(),
        source_key="github:example/project",
        event_type="github.commit.observed",
        title="Commit observed",
        summary="A commit",
        external_url="https://github.com/example/project/commit/abc123",
        occurred_at=None,
        observed_at=None,
        payload_ref="artifact://github/example/project/observations/ab/abc.json",
        payload_digest=f"sha256:{hashlib.sha256(payload_bytes).hexdigest()}",
        classification="public",
    )

    class DummySession:
        async def scalar(self, _statement):
            return observation

    class DummyArtifactStore:
        async def get_bytes(self, key):
            assert key == "github/example/project/observations/ab/abc.json"
            return payload_bytes

    monkeypatch.setattr("aeo_api.routes.sources.ArtifactStore", DummyArtifactStore)
    result = await get_observation(observation.id, DummySession())

    assert result["payload"] == {"kind": "commit", "sha": "abc123"}
    assert result["payload_redacted"] is False


@pytest.mark.asyncio
async def test_legacy_observation_is_redacted_after_digest_verification(monkeypatch) -> None:
    payload_bytes = b'{"kind":"commit","password":"fixture-legacy-value","html_url":"https://github.com/example/project?token=fixture-query"}'
    observation = SimpleNamespace(
        id=uuid4(), tenant_id=uuid4(), source_key="github:example/project",
        event_type="github.commit.observed", title="Commit observed",
        summary="Authorization: Bearer fixture-legacy-summary",
        external_url="https://github.com/example/project?token=fixture-query",
        occurred_at=None, observed_at=None, payload_ref="artifact://fixture.json",
        payload_digest=f"sha256:{hashlib.sha256(payload_bytes).hexdigest()}", classification="public",
    )

    class DummySession:
        async def scalar(self, _statement):
            return observation

    class DummyArtifactStore:
        async def get_bytes(self, _key):
            return payload_bytes

    monkeypatch.setattr("aeo_api.routes.sources.ArtifactStore", DummyArtifactStore)
    result = await get_observation(observation.id, DummySession())
    assert result["payload_redacted"] is True
    assert result["payload"]["password"] == "[REDACTED]"
    assert result["payload"]["html_url"] == "https://github.com/example/project"
    assert result["external_url"] == "https://github.com/example/project"
    assert "fixture-legacy-summary" not in result["summary"]
    assert result["payload_digest"] == observation.payload_digest


@pytest.mark.asyncio
async def test_observation_payload_digest_mismatch_is_rejected(monkeypatch) -> None:
    observation = SimpleNamespace(
        id=uuid4(),
        tenant_id=uuid4(),
        source_key="github:example/project",
        event_type="github.commit.observed",
        title="Commit observed",
        summary="A commit",
        external_url=None,
        occurred_at=None,
        observed_at=None,
        payload_ref="artifact://github/example/project/observations/ab/abc.json",
        payload_digest=f"sha256:{'0' * 64}",
        classification="public",
    )

    class DummySession:
        async def scalar(self, _statement):
            return observation

    class DummyArtifactStore:
        async def get_bytes(self, _key):
            return b'{"kind":"tampered"}'

    monkeypatch.setattr("aeo_api.routes.sources.ArtifactStore", DummyArtifactStore)
    with pytest.raises(HTTPException) as raised:
        await get_observation(observation.id, DummySession())

    assert raised.value.status_code == 503
    assert raised.value.detail == "Observation artifact failed integrity verification"
