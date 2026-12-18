"""Real PostgreSQL accounting and read authorization; synthetic settlements only."""

import os
from uuid import uuid4

import pytest
from aeo_api.routes.goals import get_goal_principal, router
from aeo_contracts.budgets import BudgetScope, BudgetSettlement, BudgetUnits, ReservationRequest
from aeo_platform.budget_models import BudgetAccount
from aeo_platform.budgets import claim_budget, release_budget, reserve_budget, settle_budget
from aeo_platform.db import get_session
from aeo_platform.goal_economics import goal_economics
from aeo_platform.goal_models import GoalVersion
from aeo_platform.goals import GoalError, GoalPrincipal
from aeo_platform.models import Asset, Goal
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, text, update
from test_authority_integration import authority  # noqa: F401
from test_missions_integration import ledger  # noqa: F401

pytestmark = pytest.mark.skipif(
    not os.getenv("AEO_TEST_DATABASE_URL"), reason="Disposable PostgreSQL only"
)
DIGEST = "sha256:" + "a" * 64


def units(cost):
    return BudgetUnits(cost_microusd=cost, requests=1, steps=1, seconds=2)


async def reserve(authority, cost):  # noqa: F811
    return await authority.run(
        reserve_budget,
        request=ReservationRequest(
            tenant_id=authority.tenant,
            goal_id=authority.ledger.goal,
            goal_version=1,
            mission_id=authority.proposed.id,
            operation_id=uuid4(),
            action_digest=DIGEST,
            amount=units(cost),
            lease_seconds=60,
        ),
    )


async def start(authority, reservation):  # noqa: F811
    result = await authority.run(
        claim_budget,
        tenant_id=authority.tenant,
        reservation_id=reservation.id,
        claim_id=uuid4(),
        action_digest=DIGEST,
    )
    assert result.newly_started
    return result.reservation


async def settle(authority, reservation, cost, measured):  # noqa: F811
    await authority.run(
        settle_budget,
        tenant_id=authority.tenant,
        reservation_id=reservation.id,
        claim_id=reservation.claim_id,
        settlement=BudgetSettlement(
            actual=units(cost), cost_measured=measured, evidence_digest=DIGEST
        ),
    )


async def snapshot(authority):  # noqa: F811
    return await authority.run(
        goal_economics,
        principal=GoalPrincipal(authority.tenant, authority.owner.id),
        goal_id=authority.ledger.goal,
    )


async def test_real_accounting_counts_once_and_read_only_http(authority):  # noqa: F811
    await settle(authority, await start(authority, await reserve(authority, 20)), 15, True)
    await settle(authority, await start(authority, await reserve(authority, 20)), 20, False)
    await reserve(authority, 10)
    await start(authority, await reserve(authority, 10))
    released = await reserve(authority, 5)
    await authority.run(release_budget, tenant_id=authority.tenant, reservation_id=released.id)
    app = FastAPI()
    app.include_router(router)
    principal = GoalPrincipal(authority.tenant, authority.owner.id)

    async def session_override():
        async with authority.ledger.sessions() as session:
            yield session

    app.dependency_overrides[get_session] = session_override
    app.dependency_overrides[get_goal_principal] = lambda: principal
    path = f"/v1/goals/{authority.ledger.goal}/economics"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture") as client:
        response = await client.get(path)
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        report = response.json()
        assert report["status"] == "current"
        assert report["account"]["spent"] == {
            "cost_microusd": "35",
            "requests": "2",
            "steps": "2",
            "seconds": "4",
        }
        assert report["account"]["reserved"]["cost_microusd"] == "20"
        assert report["account"]["remaining"]["cost_microusd"] == "45"
        assert report["usage"]["measured_flagged_cost_microusd"] == "15"
        assert report["usage"]["conservative_cost_microusd"] == "20"
        assert report["usage"]["counts"] == {
            "reserved": 1,
            "started": 1,
            "released": 1,
            "settled": 2,
            "overrun": 0,
        }
        assert report["usage"]["unreconciled_started"]["cost_microusd"] == "10"
        # The generic lifecycle route rejects this unknown action at validation.
        assert (await client.post(path, json={"cost": 0})).status_code in (405, 422)
        assert (await client.get(path)).json()["account"] == report["account"]
        principal = GoalPrincipal(authority.tenant, authority.reviewers[0].id)
        assert (await client.get(path)).status_code == 404
        principal = GoalPrincipal(uuid4(), authority.owner.id)
        assert (await client.get(path)).status_code == 404
        principal = GoalPrincipal(authority.tenant, authority.owner.id)
        async with authority.ledger.sessions.begin() as session:
            await session.execute(
                text(
                    "DELETE FROM identity.asset_acl WHERE tenant_id=:tenant AND principal_id=:owner"
                ),
                {"tenant": authority.tenant, "owner": authority.owner.id},
            )
        assert (await client.get(path)).status_code == 403


async def test_missing_month_account_and_inconsistent_balances(authority):  # noqa: F811
    async with authority.ledger.sessions.begin() as session:
        await session.execute(
            update(BudgetAccount)
            .where(
                BudgetAccount.tenant_id == authority.tenant,
                BudgetAccount.scope == BudgetScope.GOAL_MONTH,
            )
            .values(spent_cost_microusd=1)
        )
    with pytest.raises(GoalError, match="requires reconciliation") as exc:
        await snapshot(authority)
    assert exc.value.status == 409
    async with authority.ledger.sessions.begin() as session:
        await session.execute(
            delete(BudgetAccount).where(
                BudgetAccount.tenant_id == authority.tenant,
                BudgetAccount.scope == BudgetScope.GOAL_MONTH,
            )
        )
    report = await snapshot(authority)
    assert report["status"] == "not_provisioned"
    assert report["account"] is None and report["usage"] is None


async def test_overrun_is_visible_and_blocks_capacity(authority):  # noqa: F811
    await settle(authority, await start(authority, await reserve(authority, 20)), 110, True)
    report = await snapshot(authority)
    assert report["account"]["blocked"] is True
    assert report["account"]["remaining"]["cost_microusd"] == "-10"
    assert report["usage"]["counts"]["overrun"] == 1


async def test_historical_account_scope_is_rechecked(authority):  # noqa: F811
    new_asset = uuid4()
    async with authority.ledger.sessions.begin() as session:
        version = await session.scalar(
            select(GoalVersion).where(
                GoalVersion.tenant_id == authority.tenant,
                GoalVersion.goal_id == authority.ledger.goal,
                GoalVersion.version == 1,
            )
        )
        session.add(
            Asset(
                id=new_asset,
                tenant_id=authority.tenant,
                asset_type="repository",
                name="New fixture",
                canonical_ref=f"fixture/{new_asset.hex}",
                status="active",
            )
        )
        await session.flush()
        await session.execute(
            text(
                "INSERT INTO identity.asset_acl (id,tenant_id,asset_id,principal_type,principal_id,permission)"
                " VALUES (:id,:tenant,:asset,'human_user',:owner,'repo_read')"
            ),
            {
                "id": uuid4(),
                "tenant": authority.tenant,
                "asset": new_asset,
                "owner": authority.owner.id,
            },
        )
        session.add(
            GoalVersion(
                tenant_id=authority.tenant,
                goal_id=authority.ledger.goal,
                version=2,
                created_by=authority.owner.id,
                spec={**version.spec, "asset_scope": [str(new_asset)]},
            )
        )
        await session.flush()
        await session.execute(
            update(Goal).where(Goal.id == authority.ledger.goal).values(current_version=2)
        )
    report = await snapshot(authority)
    assert report["status"] == "stale_charter"
    assert report["goal_version"] == 2 and report["account"]["goal_version"] == 1
    async with authority.ledger.sessions.begin() as session:
        await session.execute(
            text(
                "DELETE FROM identity.asset_acl WHERE tenant_id=:tenant AND asset_id=:asset AND principal_id=:owner"
            ),
            {
                "tenant": authority.tenant,
                "asset": authority.ledger.asset,
                "owner": authority.owner.id,
            },
        )
    with pytest.raises(GoalError) as exc:
        await snapshot(authority)
    assert exc.value.status == 403
