import time
from uuid import uuid4

import httpx
import pytest
from aeo_api import auth
from aeo_platform.config import Settings
from fastapi import HTTPException
from starlette.requests import Request


def oidc_settings(**changes):
    return Settings(
        _env_file=None,
        **{
            "environment": "shared",
            "auth_mode": "oidc",
            "oidc_issuer": "https://identity.example.invalid",
            "oidc_introspection_url": "https://identity.example.invalid/introspect",
            "oidc_client_id": "fixture-resource-server",
            "oidc_client_secret": "fixture-only",
            "oidc_audience": "aeo-api",
            **changes,
        },
    )


def request(headers):
    return Request(
        {
            "type": "http",
            "headers": [(key.lower().encode(), value.encode()) for key, value in headers],
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"active": False},
        {"iss": "https://wrong.invalid"},
        {"aud": ["other"]},
        {"sub": ""},
        {"exp": 0},
        {"nbf": 9999999999},
        {"token_type": []},
        {"exp": True},
        {"aud": ["aeo-api", 1]},
    ],
)
async def test_introspection_rejects_invalid_claims(monkeypatch, change):
    claims = {
        "active": True,
        "iss": "https://identity.example.invalid",
        "aud": ["aeo-api"],
        "sub": "fixture-sub",
        "exp": time.time() + 60,
        **change,
    }
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        auth.httpx,
        "AsyncClient",
        lambda **kw: real_client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=claims)), **kw
        ),
    )
    with pytest.raises(HTTPException) as exc:
        await auth.introspect_token("fixture-token", oidc_settings())
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_introspection_requires_configured_https_and_does_not_follow_redirect(monkeypatch):
    with pytest.raises(HTTPException) as exc:
        await auth.introspect_token(
            "fixture-token", oidc_settings(oidc_introspection_url="http://127.0.0.1/private")
        )
    assert exc.value.status_code == 503
    seen = []

    def handle(req):
        seen.append(str(req.url))
        return httpx.Response(302, headers={"location": "https://other.invalid/token"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        auth.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw),
    )
    with pytest.raises(HTTPException) as exc:
        await auth.introspect_token("fixture-token", oidc_settings())
    assert exc.value.status_code == 503
    assert seen == ["https://identity.example.invalid/introspect"]


@pytest.mark.asyncio
async def test_introspection_accepts_only_valid_bound_access_token(monkeypatch):
    def handle(req):
        assert req.method == "POST"
        assert "token=fixture-token" in req.content.decode()
        return httpx.Response(
            200,
            json={
                "active": True,
                "iss": "https://identity.example.invalid",
                "aud": "aeo-api",
                "sub": "fixture-sub",
                "exp": time.time() + 60,
            },
        )

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        auth.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw),
    )
    assert await auth.introspect_token("fixture-token", oidc_settings()) == (
        "https://identity.example.invalid",
        "fixture-sub",
    )


@pytest.mark.asyncio
async def test_local_observer_never_grants_authenticated_identity(monkeypatch):
    monkeypatch.setattr(auth, "get_settings", lambda: Settings(_env_file=None))
    assert (await auth.get_access_context(request([]))).local
    with pytest.raises(HTTPException) as exc:
        await auth.get_access_context(request([("X-AEO-Tenant", str(uuid4()))]))
    assert exc.value.status_code == 401
    monkeypatch.setattr(
        auth, "get_settings", lambda: Settings(_env_file=None, environment="shared")
    )
    with pytest.raises(HTTPException) as exc:
        await auth.get_access_context(request([]))
    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_no_bearer_and_duplicate_bearer_fail_closed(monkeypatch):
    monkeypatch.setattr(auth, "get_settings", oidc_settings)
    for headers in (
        [("X-User-Id", str(uuid4()))],
        [("Authorization", "Bearer a"), ("Authorization", "Bearer b")],
        [("Authorization", "Bearer")],
    ):
        with pytest.raises(HTTPException) as exc:
            await auth.get_access_context(request(headers))
        assert exc.value.status_code == 401
