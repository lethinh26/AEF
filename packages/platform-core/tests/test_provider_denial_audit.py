"""A01 route/receipt regression without DB, network or mounted credentials."""

from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from aeo_api.auth import AccessContext, get_access_context
from aeo_api.routes import providers
from aeo_contracts.governance import Principal, PrincipalType, contract_digest
from aeo_contracts.providers import ProbeReason
from aeo_platform import provider_registry
from aeo_platform.authority import AuthorityError, AuthorityErrorCode
from aeo_platform.db import get_session
from aeo_platform.provider_probe import ProviderProbe
from aeo_platform.provider_transport import ProbeHTTPResponse
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import SQLAlchemyError
from test_provider_probe import BASE, HOST, KEY, FakeDNS, FakeSecrets, FakeTransport, profile


class AuditSession:
    """Observe transaction boundaries, without pretending to be PostgreSQL."""

    def __init__(self, *, fail_commit=False):
        self.rows = []
        self.pending = None
        self.events = []
        self.fail_commit = fail_commit

    def in_transaction(self):
        return self.pending is not None

    @asynccontextmanager
    async def begin(self):
        assert not self.in_transaction()
        self.pending = []
        self.events.append("begin")
        try:
            yield
            if self.fail_commit:
                raise SQLAlchemyError("synthetic private DB error")
        except BaseException:
            self.events.append("rollback")
            raise
        else:
            self.rows.extend(self.pending)
            self.events.append("commit")
        finally:
            self.pending = None

    def add(self, row):
        assert self.in_transaction()
        self.pending.append(row)

    async def flush(self):
        assert self.in_transaction()


@pytest.mark.parametrize(
    "mode,role,status,expected_audit",
    [
        ("create", "admin", 422, True),
        ("revise", "reviewer", 422, True),
        ("mismatch", "admin", 422, True),
        ("tenant", "admin", 422, True),
        ("create", None, 422, False),
        ("local", None, 401, False),
        ("audit_failure", "admin", 503, False),
    ],
)
async def test_profile_validation_audit_boundary(monkeypatch, mode, role, status, expected_audit):
    tenant, user = uuid4(), uuid4()
    config = profile(tenant_id=tenant)
    body = config.model_dump(mode="json")
    session = AuditSession(fail_commit=mode == "audit_failure")
    access = AccessContext(tenant, None if mode == "local" else user)
    checked = []

    async def membership(db, tenant_id, user_id):
        assert db is session and db.in_transaction()
        checked.append((tenant_id, user_id))
        return role

    monkeypatch.setattr(provider_registry, "active_member_role", membership)

    async def claim(db, **kwargs):
        assert mode == "tenant" and db.in_transaction()
        db.add("uncommitted mutation")
        return None, None

    async def publish(db, **kwargs):
        assert mode == "tenant" and db.in_transaction()
        raise AuthorityError(AuthorityErrorCode.INVALID)

    monkeypatch.setattr(providers, "claim_idempotency_key", claim)
    monkeypatch.setattr(providers, "publish_provider", publish)
    app = FastAPI()
    app.include_router(providers.router)
    app.dependency_overrides[get_access_context] = lambda: access
    app.dependency_overrides[get_session] = lambda: session
    marker = "http://169.254.169.254/private?credential=synthetic-marker"
    method, path = "POST", "/v1/providers"
    if mode in {"revise", "mismatch"}:
        method, path = "PATCH", "/v1/providers/" + config.id
    if mode == "mismatch":
        body["id"] = "host-marker.example"
    elif mode == "tenant":
        body["tenant_id"] = str(uuid4())
    else:
        body["base_url_secret_ref"] = marker
        body["tenant_id"] = str(uuid4())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture") as client:
        response = await client.request(
            method, path, json=body, headers={"Idempotency-Key": str(uuid4()), "If-Match": '"1"'}
        )
    assert response.status_code == status
    assert marker not in response.text and "synthetic private DB error" not in response.text
    assert checked == ([] if mode == "local" else [(tenant, user)])
    if mode == "tenant":
        assert session.events == ["begin", "rollback", "begin", "commit"]
    if expected_audit:
        [event] = session.rows
        assert event.action == "provider.profile.denied" and event.outcome == "denied"
        assert event.reason_code == "invalid_profile"
        assert event.tenant_id == tenant and event.actor == f"human_user:{user}"
        assert event.resource_id == str(event.correlation_id)
        assert event.details == {
            "operation": "provider.create" if method == "POST" else "provider.revise"
        }
    else:
        assert not session.rows


@pytest.mark.parametrize(
    "reason,url,answers,http_status,expected_calls",
    [
        (ProbeReason.ENDPOINT_DENIED, "http://169.254.169.254/private", (), 200, (1, 0, 0)),
        (ProbeReason.UNSAFE_ADDRESS, BASE, ("93.184.216.34", "169.254.169.254"), 200, (1, 1, 0)),
        (ProbeReason.REDIRECT_DENIED, BASE, ("93.184.216.34",), 307, (2, 1, 1)),
        (ProbeReason.AUTH_REJECTED, BASE, ("93.184.216.34",), 401, (2, 1, 1)),
    ],
)
async def test_probe_completion_uses_only_bounded_audit_fields(
    reason, url, answers, http_status, expected_calls
):
    config = profile(id="host-marker.example")
    actor = Principal(id=uuid4(), tenant_id=config.tenant_id, type=PrincipalType.HUMAN_USER)
    secrets, dns = FakeSecrets(base_url=url), FakeDNS(answers)
    transport = FakeTransport(ProbeHTTPResponse(http_status, b"private-response-marker"))
    result = await ProviderProbe(secrets, dns, transport).probe(config)
    assert result.reason is reason
    assert (len(secrets.calls), len(dns.calls), len(transport.calls)) == expected_calls
    session = AuditSession()
    attempt = uuid4()
    async with session.begin():
        await provider_registry._record_probe_completion(session, actor, attempt, config, result)
    [event] = session.rows
    assert event.action == "provider.probe.completed"
    assert event.tenant_id == actor.tenant_id and event.actor == f"human_user:{actor.id}"
    assert event.correlation_id == attempt and event.resource_id == str(attempt)
    assert event.outcome == ("recorded" if reason is ProbeReason.AUTH_REJECTED else "denied")
    assert event.reason_code == (None if reason is ProbeReason.AUTH_REJECTED else reason.value)
    assert event.details == {
        "version": config.version,
        "profile_digest": contract_digest(config),
        "reason": reason.value,
    }
    assert all(
        value not in str(event.details)
        for value in (HOST, KEY, url, config.id, "secret://", "private-response-marker")
    )
