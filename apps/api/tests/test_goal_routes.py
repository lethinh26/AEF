import json
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import pytest
from aeo_api import auth
from aeo_api.routes import goals
from aeo_api.routes.goals import _expected_version, get_goal_principal, router
from aeo_platform.config import Settings
from aeo_platform.db import get_session
from aeo_platform.goals import GoalError, GoalPrincipal
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError


def test_goal_error_omits_internal_exception_text():
    body = goals._error(GoalError("goal_conflict", "internal database detail"))
    assert body["code"] == "goal_conflict"
    assert "internal database detail" not in json.dumps(body)


def test_goal_routes_do_not_accept_spoofed_principal_headers(local_observer):
    app = FastAPI()
    app.include_router(router)

    async def unavailable_db():
        pytest.fail("Unauthenticated requests should never reach the database")
        yield None

    app.dependency_overrides[get_session] = unavailable_db
    with TestClient(app) as client:
        result = client.get(
            "/v1/goals",
            headers={"X-User-Id": str(uuid4()), "X-Tenant-Id": str(uuid4())},
        )
        assert result.status_code == 401


def test_mutations_require_idempotency_and_strong_if_match():
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_goal_principal] = lambda: GoalPrincipal(uuid4(), uuid4())

    async def no_db():
        yield None

    app.dependency_overrides[get_session] = no_db
    with TestClient(app) as client:
        endpoint = f"/v1/goals/{uuid4()}/activate"
        assert client.post(endpoint).status_code == 428
        assert client.post(endpoint, headers={"If-Match": '"1"'}).status_code == 400
        assert (
            client.post(
                endpoint, headers={"If-Match": 'W/"1"', "Idempotency-Key": "key"}
            ).status_code
            == 400
        )


@pytest.mark.parametrize("value", ["*", '"0"', '"-1"', "1", '"1","2"', '"2147483648"'])
def test_invalid_concurrency_tokens_are_rejected(value):
    with pytest.raises(HTTPException) as error:
        _expected_version(value)
    assert error.value.status_code == 400


def test_positive_strong_etag_is_accepted():
    assert _expected_version('"12"') == 12


@pytest.fixture
def local_goal_app(monkeypatch):
    app = FastAPI()
    app.include_router(router)
    monkeypatch.setattr(
        auth,
        "get_settings",
        lambda: Settings(_env_file=None, environment="local", auth_mode="local_observer"),
    )

    async def forbidden_session():
        pytest.fail("Missing owner must never reach the mutation session")
        yield None

    app.dependency_overrides[get_session] = forbidden_session
    factory = MagicMock()
    session = MagicMock()
    session.scalar = AsyncMock(return_value=auth.LOCAL_ACCESS.tenant_id)
    factory.begin.return_value.__aenter__.return_value = session
    monkeypatch.setattr(goals, "get_session_factory", Mock(return_value=factory))
    return app, factory, session


@pytest.mark.parametrize(
    ("method", "suffix", "operation"),
    [
        ("POST", "", "goal.create"),
        ("PATCH", "/{id}", "goal.replace_charter"),
        ("POST", "/{id}/reopen", "goal.reopen"),
        ("POST", "/{id}/activate", "goal.activate"),
    ],
)
def test_local_missing_owner_is_attributed_only_to_server_tenant(
    local_goal_app, method, suffix, operation
):
    app, factory, session = local_goal_app
    with TestClient(app) as client:
        response = client.request(
            method,
            "/v1/goals" + suffix.format(id=uuid4()),
            json={},
            headers={"X-User-Id": str(uuid4()), "X-Tenant-Id": str(uuid4())},
        )
    assert response.status_code == 401
    assert response.json() == {"detail": "Authenticated goal owner is required"}
    factory.begin.assert_called_once_with()
    factory.begin.return_value.__aexit__.assert_awaited_once_with(None, None, None)
    session.add.assert_called_once()
    row = session.add.call_args.args[0]
    assert row.tenant_id == auth.LOCAL_ACCESS.tenant_id
    assert row.actor == "anonymous:local_observer"
    assert row.action == operation
    assert row.resource_id == ("uncreated" if operation == "goal.create" else "unattributed")
    assert row.outcome == "rejected" and row.reason_code == "goal_owner_missing"
    assert row.details == {}
    assert response.headers["X-Correlation-ID"] == str(row.correlation_id)


def test_local_missing_owner_without_installed_tenant_is_denied_without_audit(local_goal_app):
    app, _, session = local_goal_app
    session.scalar.return_value = None
    with TestClient(app) as client:
        response = client.post("/v1/goals", json={})
    assert response.status_code == 401
    assert "X-Correlation-ID" not in response.headers
    session.add.assert_not_called()


def test_local_audit_commit_failure_does_not_grant_owner(local_goal_app):
    app, factory, _ = local_goal_app
    factory.begin.return_value.__aexit__.side_effect = SQLAlchemyError("fixture failure")
    with TestClient(app) as client:
        response = client.post("/v1/goals", json={})
    assert response.status_code == 401
    assert "X-Correlation-ID" not in response.headers


@pytest.mark.parametrize("same_tenant", [False, True])
def test_unattributed_identity_or_tenant_selector_cannot_write_tenant_audit(
    local_goal_app, same_tenant
):
    app, factory, _ = local_goal_app
    tenant = auth.LOCAL_ACCESS.tenant_id if same_tenant else uuid4()
    with TestClient(app) as client:
        denied = client.post("/v1/goals", json={}, headers={"X-AEO-Tenant": str(uuid4())})
        assert denied.status_code == 401
        # A context without a user is not sufficient. Only the actual local
        # observer context supplied by server configuration is attributable.
        app.dependency_overrides[auth.get_access_context] = lambda: auth.AccessContext(tenant)
        denied = client.post("/v1/goals", json={})
        assert denied.status_code == 401
        assert "X-Correlation-ID" not in denied.headers
        app.dependency_overrides.pop(auth.get_access_context)
    factory.begin.assert_not_called()


@pytest.mark.parametrize("phase", ["membership", "replay"])
async def test_authenticated_rejection_keeps_mutation_and_idempotency_denied(monkeypatch, phase):
    principal = GoalPrincipal(uuid4(), uuid4())
    goal_id = uuid4()
    error = GoalError("goal_owner_not_authorized", "Active tenant membership is required", 403)
    session = MagicMock()
    session.scalar = AsyncMock(return_value=principal.tenant_id)
    member = AsyncMock(side_effect=error if phase == "membership" else None)
    record = object()
    claim = AsyncMock(return_value=(record, {"metadata": {}}))
    replay = AsyncMock(side_effect=error)
    complete = Mock()
    callback = AsyncMock()
    monkeypatch.setattr(goals, "require_active_member", member)
    monkeypatch.setattr(goals, "claim_idempotency_key", claim)
    monkeypatch.setattr(goals, "authorize_goal_replay", replay)
    monkeypatch.setattr(goals, "complete_idempotency", complete)
    response = await goals._mutate(
        session,
        principal,
        operation="goal.activate",
        payload={},
        idempotency_key="fixture-key",
        callback=callback,
        goal_id=goal_id,
    )
    assert response.status_code == 403
    row = session.add.call_args.args[0]
    assert row.tenant_id == principal.tenant_id
    assert row.actor == f"human_user:{principal.user_id}"
    assert row.resource_id == str(goal_id)
    assert row.reason_code == error.code
    assert json.loads(response.body)["correlation_id"] == str(row.correlation_id)
    assert "Idempotency-Replayed" not in response.headers
    session.begin.return_value.__aexit__.assert_awaited_once_with(None, None, None)
    session.begin_nested.assert_not_called()
    callback.assert_not_awaited()
    complete.assert_not_called()
    if phase == "membership":
        claim.assert_not_awaited()
        replay.assert_not_awaited()
    else:
        claim.assert_awaited_once()
        replay.assert_awaited_once()
