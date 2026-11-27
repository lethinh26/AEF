"""HTTP integration over the real PostgreSQL portfolio and governance fixtures.

Only the authenticated identity dependency is overridden. The actual membership,
authority, scheduler, ledger, resource lease and idempotency services run.
"""

import os
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
import test_portfolio_integration
from aeo_api.auth import AccessContext, get_access_context
from aeo_api.main import create_app
from aeo_contracts.governance import ControlMode
from aeo_platform.budget_models import BudgetReservation
from aeo_platform.db import get_session
from aeo_platform.models import IdempotencyKey, Organization, User
from aeo_platform.portfolio_models import DecisionRecord, ResourceLeaseRow, SchedulerConfigVersion
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from test_authority_integration import authority  # noqa: F401
from test_missions_integration import ledger  # noqa: F401
from test_portfolio_integration import config

portfolio = test_portfolio_integration.portfolio

pytestmark = pytest.mark.skipif(
    not os.getenv("AEO_TEST_DATABASE_URL"), reason="Requires disposable migrated PostgreSQL"
)


def headers(version=None, *, key=None):
    value = {"Idempotency-Key": str(key or uuid4())}
    if version is not None:
        value["If-Match"] = f'"{version}"'
    return value


@asynccontextmanager
async def http(portfolio):
    app = create_app()
    identity = [AccessContext(portfolio.tenant, portfolio.owner.id)]

    async def session():
        async with portfolio.ledger.sessions() as value:
            yield value

    app.dependency_overrides[get_access_context] = lambda: identity[0]
    app.dependency_overrides[get_session] = session
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://fixture"
        ) as client:
            yield client, identity
    finally:
        async with portfolio.ledger.sessions.begin() as session:
            await session.execute(
                IdempotencyKey.__table__.delete().where(
                    IdempotencyKey.tenant_id == portfolio.tenant
                )
            )


async def count(portfolio, model):
    async with portfolio.ledger.sessions() as session:
        return await session.scalar(
            select(func.count()).select_from(model).where(model.tenant_id == portfolio.tenant)
        )


async def role(portfolio, user, role_name):
    async with portfolio.ledger.sessions.begin() as session:
        await session.execute(
            text(
                "UPDATE identity.memberships SET role=:role WHERE tenant_id=:tenant AND user_id=:user"
            ),
            {"role": role_name, "tenant": portfolio.tenant, "user": user},
        )


async def test_portfolio_http_config_schedule_priority_and_fenced_stop(portfolio):
    await portfolio.approve_all()
    mission_id = portfolio.ledger.spec.id
    base = "/v1/portfolio"
    priority_url = f"{base}/missions/{mission_id}/priority"
    spec = config().model_dump(mode="json")
    async with http(portfolio) as (client, identity):
        identity[0] = AccessContext(portfolio.tenant, None)
        assert (await client.get(base)).status_code == 401
        assert (await client.post(base + "/schedule", headers=headers())).status_code == 401
        reviewer = portfolio.authority.reviewers[0].id
        identity[0] = AccessContext(portfolio.tenant, reviewer)
        assert (await client.get(base)).status_code == 403
        assert (await client.get(priority_url)).status_code == 403
        assert (
            await client.put(base + "/config", json=spec, headers=headers(0))
        ).status_code == 403

        identity[0] = AccessContext(portfolio.tenant, portfolio.owner.id)
        initial = await client.get(base)
        assert initial.status_code == 200, initial.text
        assert initial.json()["scheduler"] == {"version": 0, "config": None}
        assert initial.json()["missions"][0]["mission_id"] == str(mission_id)
        assert initial.headers["cache-control"] == "no-store"
        assert (await client.put(base + "/config", json=spec, headers=headers())).status_code == 428
        malformed = {**headers(), "If-Match": "0"}
        assert (await client.put(base + "/config", json=spec, headers=malformed)).status_code == 400
        assert (
            await client.put(
                base + "/config", json={**spec, "tenant_id": str(uuid4())}, headers=headers(0)
            )
        ).status_code == 422

        key = headers(0)
        first = await client.put(base + "/config", json=spec, headers=key)
        assert first.status_code == 200, first.text
        assert first.json() == {"version": 1, "config": spec}
        replay = await client.put(base + "/config", json=spec, headers=key)
        assert replay.status_code == 200 and replay.headers["idempotency-replayed"] == "true"
        assert await count(portfolio, SchedulerConfigVersion) == 1
        assert (
            await client.put(base + "/config", json=spec, headers=headers(0))
        ).status_code == 412
        assert (
            await client.put(base + "/config", json={**spec, "mission_slots": 4}, headers=key)
        ).status_code == 409
        assert (await client.post(base + "/schedule", headers=key)).status_code == 409

        # Security administrators have the same scheduler administration role.
        # Owner and reviewer without that role have no tenant-wide write access.
        await role(portfolio, reviewer, "security_admin")
        identity[0] = AccessContext(portfolio.tenant, reviewer)
        assert (await client.get(base)).status_code == 200
        priority = {"priority": 80, "emergency": True, "benefit_band": "high"}
        priority_key = headers(0)
        changed = await client.put(priority_url, json=priority, headers=priority_key)
        assert changed.status_code == 200, changed.text
        assert changed.json()["version"] == 1 and changed.json()["priority"]["priority"] == 80
        await role(portfolio, reviewer, "reviewer")
        assert (
            await client.put(priority_url, json=priority, headers=priority_key)
        ).status_code == 403

        identity[0] = AccessContext(portfolio.tenant, portfolio.owner.id)
        assert (
            await client.put(priority_url, json=priority, headers=headers(0))
        ).status_code == 412
        assert (await client.get(f"{base}/missions/{uuid4()}/priority")).status_code == 404
        tick_key = headers()
        tick = await client.post(base + "/schedule", headers=tick_key)
        assert tick.status_code == 200, tick.text
        decision = tick.json()["decision"]
        assert decision["selected_mission_ids"] == [str(mission_id)]
        assert decision["budget_reserved"] is False
        assert await count(portfolio, BudgetReservation) == 0
        assert (await portfolio.ledger.current()).state.value == "RESERVING"
        repeated = await client.post(base + "/schedule", headers=tick_key)
        assert repeated.status_code == 200 and repeated.headers["idempotency-replayed"] == "true"
        assert repeated.json()["decision"] == decision
        assert await count(portfolio, DecisionRecord) == 1
        assert await count(portfolio, ResourceLeaseRow) == 1
        detail = await client.get(f"{base}/decisions/{decision['id']}")
        assert detail.json() == decision
        status = (await client.get(base)).json()
        assert status["lease_counts"] == {"allocated": 1}
        assert status["decisions"][0]["selected_count"] == 1
        lease = status["leases"][0]
        lease_url = f"{base}/leases/{lease['id']}"
        assert (await client.get(lease_url)).json() == lease
        stop_url = lease_url + "/request-reconciliation"
        assert (
            await client.post(stop_url, json={"fence": lease["fence"]}, headers=headers())
        ).status_code == 428
        assert (
            await client.post(
                stop_url, json={"fence": lease["fence"] + 1}, headers=headers(lease["row_version"])
            )
        ).status_code == 404
        assert (
            await client.post(
                stop_url, json={"fence": lease["fence"]}, headers=headers(lease["row_version"] + 1)
            )
        ).status_code == 412
        assert (
            await client.post(
                stop_url,
                json={"fence": lease["fence"], "worker_stopped": True},
                headers=headers(lease["row_version"]),
            )
        ).status_code == 422
        stop_key = headers(lease["row_version"])
        stopped = await client.post(stop_url, json={"fence": lease["fence"]}, headers=stop_key)
        assert stopped.status_code == 200, stopped.text
        assert stopped.json()["state"] == "reconciliation_required"
        assert stopped.json()["released_at"] is None
        stop_replay = await client.post(stop_url, json={"fence": lease["fence"]}, headers=stop_key)
        assert stop_replay.status_code == 200 and stop_replay.json() == stopped.json()
        assert stop_replay.headers["idempotency-replayed"] == "true"
        # No trusted proof or direct release endpoint exists.
        assert (
            await client.post(
                lease_url + "/reconcile", json={"worker_stopped": True}, headers=headers()
            )
        ).status_code == 404
        assert (await client.post(lease_url + "/claim", headers=headers())).status_code == 404
        sweep_key = headers()
        swept = await client.post(base + "/sweep", headers=sweep_key)
        assert swept.status_code == 200 and swept.json() == {"marked": 0}
        sweep_replay = await client.post(base + "/sweep", headers=sweep_key)
        assert (
            sweep_replay.status_code == 200
            and sweep_replay.headers["idempotency-replayed"] == "true"
        )
        assert (await client.get(base)).json()["lease_counts"] == {"reconciliation_required": 1}


async def test_portfolio_attention_owner_scope_and_cross_tenant_http(portfolio):
    await portfolio.approve_all()
    await portfolio.configure()
    await portfolio.authority.control(ControlMode.STOP)
    base = "/v1/portfolio"
    tenant, user = uuid4(), uuid4()
    async with portfolio.ledger.sessions.begin() as session:
        session.add(Organization(id=tenant, name="HTTP fixture", slug="fixture-" + tenant.hex))
        session.add(User(id=user, email=f"{user}@fixture.invalid", display_name="Fixture"))
        await session.flush()
        await session.execute(
            text(
                "INSERT INTO identity.memberships (id,tenant_id,user_id,role) VALUES (:id,:tenant,:user,'admin')"
            ),
            {"id": uuid4(), "tenant": tenant, "user": user},
        )
    try:
        async with http(portfolio) as (client, identity):
            tick = await client.post(base + "/schedule", headers=headers())
            assert tick.status_code == 200, tick.text
            decision = tick.json()["decision"]
            assert decision["none_reason"] == "authority_denied"
            attention = (await client.get(base + "/attention")).json()["items"]
            assert len(attention) == 1 and attention[0]["reason"] == "authority_denied"
            item_id = attention[0]["id"]
            url = base + f"/attention/{item_id}/acknowledge"

            # Existing admin in another tenant cannot read/ack the first tenant.
            identity[0] = AccessContext(tenant, user)
            foreign = await client.get(base)
            assert foreign.status_code == 200, foreign.text
            assert foreign.json()["decisions"] == []
            assert (await client.get(base + f"/decisions/{decision['id']}")).status_code == 404
            assert (await client.get(base + "/attention")).json() == {"items": []}
            assert (await client.post(url, headers=headers())).status_code == 404
            assert (
                await client.get(base + f"/missions/{portfolio.ledger.spec.id}/priority")
            ).status_code == 404

            identity[0] = AccessContext(portfolio.tenant, portfolio.authority.reviewers[0].id)
            assert (await client.get(base + "/attention")).json() == {"items": []}
            assert (await client.post(url, headers=headers())).status_code == 403

            # The active goal owner has queue access without admin privileges.
            await role(portfolio, portfolio.owner.id, "member")
            identity[0] = AccessContext(portfolio.tenant, portfolio.owner.id)
            assert (await client.get(base)).status_code == 403
            assert (await client.get(base + "/attention")).json()["items"][0]["id"] == item_id
            ack_key = headers()
            ack = await client.post(url, headers=ack_key)
            assert ack.status_code == 200, ack.text
            assert ack.json()["resolved_at"] is not None
            ack_replay = await client.post(url, headers=ack_key)
            assert (
                ack_replay.status_code == 200
                and ack_replay.headers["idempotency-replayed"] == "true"
            )
            assert (await client.get(base + "/attention")).json() == {"items": []}
            assert await count(portfolio, ResourceLeaseRow) == 0
            async with portfolio.ledger.sessions.begin() as session:
                await session.execute(
                    text(
                        "UPDATE identity.memberships SET status='inactive' WHERE tenant_id=:tenant AND user_id=:user"
                    ),
                    {"tenant": portfolio.tenant, "user": portfolio.owner.id},
                )
            assert (await client.post(url, headers=ack_key)).status_code == 403
    finally:
        async with portfolio.ledger.sessions.begin() as session:
            await session.execute(
                IdempotencyKey.__table__.delete().where(IdempotencyKey.tenant_id == tenant)
            )
            await session.execute(
                text("DELETE FROM identity.memberships WHERE tenant_id=:tenant"), {"tenant": tenant}
            )
            await session.execute(User.__table__.delete().where(User.id == user))
            await session.execute(Organization.__table__.delete().where(Organization.id == tenant))
