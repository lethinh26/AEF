from uuid import uuid4

import pytest
from aeo_api.routes.goals import _expected_version, get_goal_principal, router
from aeo_platform.db import get_session
from aeo_platform.goals import GoalPrincipal
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient


def test_goal_routes_do_not_accept_spoofed_principal_headers():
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
