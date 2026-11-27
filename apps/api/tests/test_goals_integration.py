"""Opt-in PostgreSQL Goal OS contract; run only against a disposable test DB."""

import asyncio
import os
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from aeo_api.routes.goals import get_goal_principal, router
from aeo_contracts.goals import MeasurementSample
from aeo_platform.db import get_session
from aeo_platform.goal_refresh import refresh_active_goals
from aeo_platform.goals import GoalError, GoalPrincipal, record_goal_measurement, refresh_goal
from aeo_platform.models import Asset, AuditEvent, Organization, OutboxEvent, User
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DATABASE_URL = os.getenv("AEO_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    DATABASE_URL is None, reason="Set AEO_TEST_DATABASE_URL for disposable PostgreSQL"
)


@pytest.mark.asyncio
async def test_goal_owner_version_measurement_and_audit_contract():
    tenant_id, user_id, other_id, asset_id = (uuid4() for _ in range(4))
    owner = GoalPrincipal(tenant_id, user_id)
    other = GoalPrincipal(tenant_id, other_id)
    engine = create_async_engine(DATABASE_URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    charter = {
        "objective": "Reduce errors",
        "asset_scope": [f"https://example.invalid/{asset_id}"],
        "horizon": (now.date() + timedelta(days=180)).isoformat(),
        "measures": [
            {
                "id": "availability",
                "sli": "success / eligible",
                "target": 0.999,
                "window": "30d",
                "source": "otel://fixture/availability",
                "minimum_samples": 10,
            }
        ],
        "guardrails": [
            {
                "kind": "metric_threshold",
                "id": "availability_floor",
                "metric_id": "availability",
                "comparison": "gte",
                "threshold": 0.85,
            }
        ],
        "autonomy_profile": "branch_only",
        "spending": {"budget_usd_per_month": 100, "per_mission_usd": 10},
        "stop_conditions": ["source_stale", "owner_revoked"],
    }
    app = FastAPI()
    app.include_router(router)

    async def fixture_session():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_session] = fixture_session
    app.dependency_overrides[get_goal_principal] = lambda: owner

    def headers(revision=None, key=None):
        result = {"Idempotency-Key": key or str(uuid4())}
        if revision is not None:
            result["If-Match"] = f'"{revision}"'
        return result

    try:
        async with factory.begin() as session:
            session.add(
                Organization(id=tenant_id, slug=f"goal-{tenant_id.hex}", name="Goal fixture")
            )
            session.add_all(
                [
                    User(id=user_id, email=f"{user_id}@fixture.invalid", display_name="Owner"),
                    User(id=other_id, email=f"{other_id}@fixture.invalid", display_name="Other"),
                ]
            )
            await session.flush()
            session.add(
                Asset(
                    id=asset_id,
                    tenant_id=tenant_id,
                    asset_type="repository",
                    name="Fixture",
                    canonical_ref=f"https://example.invalid/{asset_id}",
                    status="active",
                )
            )
            await session.flush()
            for member_id in (user_id, other_id):
                await session.execute(
                    text(
                        "INSERT INTO identity.memberships (id, tenant_id, user_id, role) "
                        "VALUES (:id, :tenant, :user, 'member')"
                    ),
                    {"id": uuid4(), "tenant": tenant_id, "user": member_id},
                )
            await session.execute(
                text(
                    "INSERT INTO identity.asset_acl "
                    "(id, tenant_id, asset_id, principal_type, principal_id, permission) "
                    "VALUES (:id, :tenant, :asset, 'human_user', :user, 'repo_read')"
                ),
                {"id": uuid4(), "tenant": tenant_id, "asset": asset_id, "user": user_id},
            )

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://fixture"
        ) as client:
            created = await client.post(
                "/v1/goals", json={"spec": charter}, headers=headers(key="create")
            )
            assert created.status_code == 201, created.text
            result = created.json()
            goal_id = UUID(result["metadata"]["id"])
            url = f"/v1/goals/{goal_id}"
            assert result["status"]["lifecycle"] == "draft"
            assert result["metadata"]["owner_user_id"] == str(user_id)
            assert result["spec"]["asset_scope"] == [str(asset_id)]
            assert created.headers["etag"] == '"1"'
            replay = await client.post(
                "/v1/goals", json={"spec": charter}, headers=headers(key="create")
            )
            assert replay.status_code == 201 and replay.json() == result
            assert replay.headers["Idempotency-Replayed"] == "true"
            duplicate_scope = await client.post(
                "/v1/goals",
                json={
                    "spec": {**charter, "asset_scope": [str(asset_id), charter["asset_scope"][0]]}
                },
                headers=headers(),
            )
            assert duplicate_scope.status_code == 422
            conflicting = await client.post(
                "/v1/goals",
                json={"spec": {**charter, "objective": "Different"}},
                headers=headers(key="create"),
            )
            assert conflicting.status_code == 409

            app.dependency_overrides[get_goal_principal] = lambda: other
            assert (await client.get(url)).status_code == 404
            assert (
                await client.post("/v1/goals", json={"spec": charter}, headers=headers())
            ).status_code == 403
            app.dependency_overrides[get_goal_principal] = lambda: owner

            premature = await client.post(url + "/activate", headers=headers(1))
            assert premature.status_code == 409
            validating = await client.post(url + "/validate", headers=headers(1))
            assert validating.status_code == 200
            assert validating.json()["status"]["lifecycle"] == "validating"
            assert (await client.post(url + "/activate", headers=headers(2))).status_code == 409

            low_count = MeasurementSample(
                metric_id="availability",
                goal_version=1,
                measured_at=now - timedelta(minutes=2),
                source="otel://fixture/availability",
                window="30d",
                value=0.9,
                sample_count=9,
            )
            async with factory.begin() as session:
                measured = await record_goal_measurement(
                    session, tenant_id, goal_id, low_count, now=now
                )
                assert measured["health"]["measurements"][0]["reason"] == "insufficient_samples"
            assert (await client.post(url + "/activate", headers=headers(3))).status_code == 409

            fresh = low_count.model_copy(
                update={
                    "sample_count": 10,
                    "measured_at": now - timedelta(minutes=1),
                }
            )
            async with factory.begin() as session:
                measured = await record_goal_measurement(
                    session, tenant_id, goal_id, fresh, now=now
                )
                replayed = await record_goal_measurement(
                    session, tenant_id, goal_id, fresh, now=now
                )
                assert measured["row_version"] == replayed["row_version"] == 4
            first, second = await asyncio.gather(
                client.post(url + "/activate", headers=headers(4)),
                client.post(url + "/activate", headers=headers(4)),
            )
            assert sorted([first.status_code, second.status_code]) == [200, 412]
            activated = (first if first.status_code == 200 else second).json()
            assert activated["status"]["lifecycle"] == "active"
            assert activated["health"]["write_eligible"]

            healthy_sweep = await refresh_active_goals(factory, now=datetime.now(UTC), limit=1)
            assert healthy_sweep.checked == 1
            assert healthy_sweep.degraded == 0
            assert healthy_sweep.next_cursor == goal_id
            end_sweep = await refresh_active_goals(
                factory, now=now, cursor=healthy_sweep.next_cursor, limit=1
            )
            assert end_sweep.checked == 0 and end_sweep.next_cursor is None

            sweep = await refresh_active_goals(factory, now=now + timedelta(hours=25))
            assert sweep.checked >= 1 and sweep.degraded >= 1 and sweep.failed == 0
            # A repeated sweep cannot create another degradation event.
            repeated = await refresh_active_goals(factory, now=now + timedelta(hours=25))
            assert repeated.degraded == 0
            degraded = (await client.get(url)).json()
            assert degraded["status"]["lifecycle"] == "degraded"
            assert not degraded["health"]["write_eligible"]
            replaced = await client.patch(url, json={"spec": charter}, headers=headers(6))
            assert replaced.status_code == 200, replaced.text
            replacement = replaced.json()
            assert replacement["metadata"]["version"] == 2
            assert replacement["status"]["lifecycle"] == "validating"
            assert replacement["health"]["measurements"][0]["reason"] == "missing"
            async with factory.begin() as session:
                with pytest.raises(GoalError, match="not current"):
                    await record_goal_measurement(session, tenant_id, goal_id, fresh, now=now)
                current = fresh.model_copy(update={"goal_version": 2})
                await record_goal_measurement(session, tenant_id, goal_id, current, now=now)
            reactivated = await client.post(url + "/activate", headers=headers(8))
            assert reactivated.status_code == 200
            async with factory.begin() as session:
                await session.execute(
                    text("DELETE FROM identity.asset_acl WHERE tenant_id = :tenant"),
                    {"tenant": tenant_id},
                )
                revoked = await refresh_goal(session, tenant_id, goal_id, now=now)
                assert revoked["status"]["lifecycle"] == "degraded"
                assert not revoked["health"]["scope_authorized"]
                assert not revoked["health"]["write_eligible"]
                assert revoked["health"]["measurements"][0]["value"] is None
            revoked_replay = await client.post(
                "/v1/goals", json={"spec": charter}, headers=headers(key="create")
            )
            assert revoked_replay.status_code == 403

            evidence = (await client.get(url + "/evidence")).json()
            assert [item["version"] for item in evidence["versions"]] == [2, 1]
            assert any(row["outcome"] == "rejected" for row in evidence["audit"])
            assert any(row["reason_code"] == "scope_or_owner_revoked" for row in evidence["audit"])
            assert any(row["reason_code"] == "measurement_unavailable" for row in evidence["audit"])

        async with factory() as session:
            events = list(
                await session.scalars(
                    select(OutboxEvent)
                    .where(OutboxEvent.tenant_id == tenant_id, OutboxEvent.aggregate_type == "goal")
                    .order_by(OutboxEvent.aggregate_version)
                )
            )
            assert [event.aggregate_version for event in events] == list(range(1, 11))
            assert events[-1].event_type == "goal.degraded"
            audit = list(
                await session.scalars(
                    select(AuditEvent).where(
                        AuditEvent.tenant_id == tenant_id, AuditEvent.outcome == "success"
                    )
                )
            )
            assert len(audit) == len(events)
    finally:
        # Every row is constrained to this test's random tenant or users.
        async with factory.begin() as session:
            for table in (
                "infra.idempotency_keys",
                "infra.audit_events",
                "infra.outbox_events",
                "planning.goal_measurements",
                "planning.goal_versions",
                "planning.goals",
                "identity.asset_acl",
                "identity.memberships",
                "identity.assets",
            ):
                await session.execute(
                    text(f"DELETE FROM {table} WHERE tenant_id = :tenant"), {"tenant": tenant_id}
                )
            await session.execute(
                text("DELETE FROM identity.users WHERE id IN (:owner, :other)"),
                {"owner": user_id, "other": other_id},
            )
            await session.execute(
                text("DELETE FROM identity.organizations WHERE id = :tenant"), {"tenant": tenant_id}
            )
        await engine.dispose()
