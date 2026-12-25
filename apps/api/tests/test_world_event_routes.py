"""World router fail-closed tests without a configured database or external services."""

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from aeo_api.auth import AccessContext, get_access_context
from aeo_api.main import create_app
from aeo_contracts.governance import Principal, PrincipalType
from aeo_contracts.world_events import SourceBinding, StreamKind
from aeo_platform.db import get_session
from aeo_platform.world_event_installation import (
    SignedSourceMount,
    WorldEventManifest,
    WorldInstallationError,
    compose_world_ingress,
)
from aeo_platform.world_events import (
    MAX_BODY_BYTES,
    SignedWorldIngress,
    SignedWorldIngressRegistry,
    WorldEventError,
)
from sqlalchemy.ext.asyncio import AsyncSession


def configured_source():
    binding = SourceBinding(
        collector=Principal(
            id=uuid4(),
            tenant_id=uuid4(),
            type=PrincipalType.SERVICE_WORKER,
        ),
        source_id=uuid4(),
        asset_id=uuid4(),
        kind=StreamKind.GITHUB_WORKFLOW_RUN,
        provider="github",
        external_id="fixture/repo",
        canonical_url="https://github.com/fixture/repo",
        repository_id=123,
    )
    key = b"disposable-fixture-key-not-for-production"
    ingress = SignedWorldIngress(
        authenticated_principal=binding.collector, binding=binding, secret=key
    )
    return binding, key, ingress


def payload():
    now = datetime.now(UTC)
    return json.dumps(
        {
            "repository": {"id": 123, "full_name": "fixture/repo"},
            "action": "completed",
            "workflow_run": {
                "id": 42,
                "run_attempt": 1,
                "created_at": (now - timedelta(minutes=1)).isoformat(),
                "updated_at": now.isoformat(),
                "status": "completed",
                "conclusion": "success",
            },
        }
    ).encode()


def headers(body, key):
    return {
        "Content-Type": "application/json",
        "X-GitHub-Event": "workflow_run",
        "X-GitHub-Delivery": str(uuid4()),
        "X-Hub-Signature-256": "sha256=" + hmac.new(key, body, hashlib.sha256).hexdigest(),
    }


@pytest.fixture
def app():
    app = create_app()

    async def unbound_session():
        # No database is available. Every rejection must occur before any DB
        # statement. A regression that attempts a query raises immediately.
        async with AsyncSession() as session:
            yield session

    async def local_access():
        return AccessContext(tenant_id=uuid4())

    app.dependency_overrides[get_session] = unbound_session
    app.dependency_overrides[get_access_context] = local_access
    return app


@pytest.mark.asyncio
async def test_ingress_installation_expires_with_lifespan(app, monkeypatch):
    from aeo_platform.config import Settings

    binding, key, _ = configured_source()
    manifest = WorldEventManifest(
        sources=(SignedSourceMount(binding=binding, secret_mount_name="fixture-hmac"),)
    )
    mounts = {"manifest": manifest.model_dump_json().encode(), "fixture-hmac": key}
    monkeypatch.setattr(
        "aeo_platform.world_event_installation._read_mount", lambda root, name, limit: mounts[name]
    )
    settings = Settings(_env_file=None, world_event_manifest_name="manifest")
    monkeypatch.setattr("aeo_api.main.get_settings", lambda: settings)
    async with app.router.lifespan_context(app):
        assert app.state.world_event_ingress_registry.resolve(binding.source_id)
    assert getattr(app.state, "world_event_ingress_registry", None) is None
    del mounts["fixture-hmac"]
    with pytest.raises(WorldInstallationError):
        async with app.router.lifespan_context(app):
            pytest.fail("Missing key must prevent startup")


def test_ingress_registry_rejects_duplicate_source_and_shared_secret():
    binding, key, ingress = configured_source()
    registry = SignedWorldIngressRegistry((ingress,))
    assert registry.resolve(binding.source_id) is ingress
    with pytest.raises(WorldEventError):
        registry.resolve(uuid4())
    with pytest.raises(WorldEventError):
        SignedWorldIngressRegistry((ingress, ingress))
    other_binding = binding.model_copy(update={"source_id": uuid4()})
    other = SignedWorldIngress(
        authenticated_principal=other_binding.collector, binding=other_binding, secret=key
    )
    with pytest.raises(WorldEventError):
        SignedWorldIngressRegistry((ingress, other))


def test_installed_source_configuration_does_not_accept_shared_or_extra_mounts():
    binding, key, _ = configured_source()
    manifest = WorldEventManifest(
        sources=(
            SignedSourceMount(
                binding=binding,
                secret_mount_name="fixture-hmac",
            ),
        )
    )
    registry = compose_world_ingress(manifest, {"fixture-hmac": key})
    assert isinstance(registry.resolve(binding.source_id), SignedWorldIngress)
    for keys in ({}, {"fixture-hmac": b"too-short"}, {"fixture-hmac": key, "extra": key}):
        with pytest.raises(WorldInstallationError):
            compose_world_ingress(manifest, keys)
    duplicate = manifest.model_copy(update={"sources": (manifest.sources[0], manifest.sources[0])})
    with pytest.raises(WorldInstallationError):
        compose_world_ingress(duplicate, {"fixture-hmac": key})


@pytest.mark.asyncio
async def test_disabled_and_unconfigured_routes_fail_closed(app):
    binding, key, ingress = configured_source()
    body = payload()
    path = f"/v1/world/events/sources/{binding.source_id}/ingest"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(path, content=body, headers=headers(body, key))
        assert response.status_code == 503
        app.state.world_event_ingress_registry = SignedWorldIngressRegistry((ingress,))
        response = await client.post(
            f"/v1/world/events/sources/{uuid4()}/ingest", content=body, headers=headers(body, key)
        )
        assert response.status_code == 401
        response = await client.get(f"/v1/world/events/sources/{binding.source_id}/cursor")
        assert response.status_code == 401


@pytest.mark.asyncio
async def test_signed_ingress_rejects_invalid_auth_and_unbounded_or_ambiguous_body(app):
    binding, key, ingress = configured_source()
    app.state.world_event_ingress_registry = SignedWorldIngressRegistry((ingress,))
    path = f"/v1/world/events/sources/{binding.source_id}/ingest"
    body = payload()
    signed = headers(body, key)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        cases = [
            (body + b" ", signed, 401),
            (body, {**signed, "X-Hub-Signature-256": "sha1=" + "0" * 40}, 401),
            (body, {**signed, "Content-Encoding": "gzip"}, 415),
            (body, {**signed, "Content-Type": "text/plain"}, 415),
            (body, {**signed, "Content-Length": str(MAX_BODY_BYTES + 1)}, 413),
            (body, {**signed, "Content-Length": "2"}, 400),
            (body, {**signed, "X-GitHub-Delivery": "not-a-uuid"}, 400),
            (
                body,
                list(signed.items()) + [("X-Hub-Signature-256", signed["X-Hub-Signature-256"])],
                400,
            ),
        ]
        for data, request_headers, expected in cases:
            response = await client.post(path, content=data, headers=request_headers)
            assert response.status_code == expected, response.text
        oversized = b"x" * (MAX_BODY_BYTES + 1)

        async def chunks():
            yield oversized[:MAX_BODY_BYTES]
            yield oversized[MAX_BODY_BYTES:]

        response = await client.post(path, content=chunks(), headers=headers(oversized, key))
        assert response.status_code == 413
        duplicate_keys = b'{"action":"completed","action":"requested"}'
        response = await client.post(
            path, content=duplicate_keys, headers=headers(duplicate_keys, key)
        )
        assert response.status_code == 422
        wrong_repo = json.loads(body)
        wrong_repo["repository"]["id"] = 456
        data = json.dumps(wrong_repo).encode()
        response = await client.post(path, content=data, headers=headers(data, key))
        assert response.status_code == 403
        assert key.decode() not in response.text
