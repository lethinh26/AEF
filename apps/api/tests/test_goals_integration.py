"""Opt-in PostgreSQL Goal OS contract; run only against a disposable test DB."""

import asyncio
import os
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from aeo_api import auth
from aeo_api.routes import goals as goal_routes
from aeo_api.routes.goals import get_goal_principal, router
from aeo_contracts.goals import MeasurementSample
from aeo_platform.config import Settings
from aeo_platform.db import get_session
from aeo_platform.goal_models import GoalVersion
from aeo_platform.goal_refresh import refresh_active_goals
from aeo_platform.goals import GoalError, GoalPrincipal, record_goal_measurement, refresh_goal
from aeo_platform.identity_models import OIDCIdentity
from aeo_platform.models import (
    Asset,
    AuditEvent,
    Goal,
    IdempotencyKey,
    Organization,
    OutboxEvent,
    User,
)
from fastapi import FastAPI, Request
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

            healthy_sweep = await refresh_active_goals(
                factory, now=datetime.now(UTC), limit=1, tenant_scope=tenant_id
            )
            assert healthy_sweep.checked == 1
            assert healthy_sweep.degraded == 0
            assert healthy_sweep.next_cursor == goal_id
            end_sweep = await refresh_active_goals(
                factory, now=now, cursor=healthy_sweep.next_cursor, limit=1, tenant_scope=tenant_id
            )
            assert end_sweep.checked == 0 and end_sweep.next_cursor is None

            sweep = await refresh_active_goals(
                factory, now=now + timedelta(hours=25), tenant_scope=tenant_id
            )
            assert sweep.checked == 1 and sweep.degraded == 1 and sweep.failed == 0
            # A repeated sweep cannot create another degradation event.
            repeated = await refresh_active_goals(
                factory, now=now + timedelta(hours=25), tenant_scope=tenant_id
            )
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


async def test_goal_denial_audit_trusted_ingress(monkeypatch):
    """Exercise real auth membership lookup and committed denials in the fixture."""
    tenant, user, asset, absent_tenant = (uuid4() for _ in range(4))
    issuer, subject = "https://fixture.invalid", f"goal-audit-{user}"
    engine = create_async_engine(DATABASE_URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    charter = {
        "objective": "Reduce errors",
        "asset_scope": [str(asset)],
        "horizon": (now.date() + timedelta(days=90)).isoformat(),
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
        "stop_conditions": ["owner_revoked"],
    }
    app = FastAPI()
    app.include_router(router)

    async def fixture_session():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_session] = fixture_session
    monkeypatch.setattr(auth, "get_session_factory", lambda: factory)
    monkeypatch.setattr(goal_routes, "get_session_factory", lambda: factory)

    async def snapshot():
        # Read from a separate session after every request. Include response
        # bodies so denied replay cannot silently replace successful cache.
        async with factory() as session:
            result = []
            for statement in (
                select(Goal.id, Goal.status, Goal.owner_id, Goal.current_version, Goal.row_version)
                .where(Goal.tenant_id == tenant)
                .order_by(Goal.id),
                select(GoalVersion.goal_id, GoalVersion.version, GoalVersion.spec)
                .where(GoalVersion.tenant_id == tenant)
                .order_by(GoalVersion.goal_id, GoalVersion.version),
                select(OutboxEvent.id)
                .where(OutboxEvent.tenant_id == tenant)
                .order_by(OutboxEvent.id),
                select(
                    IdempotencyKey.id,
                    IdempotencyKey.key,
                    IdempotencyKey.request_hash,
                    IdempotencyKey.response_status,
                    IdempotencyKey.response_body,
                )
                .where(IdempotencyKey.tenant_id == tenant)
                .order_by(IdempotencyKey.id),
            ):
                result.append(tuple((await session.execute(statement)).all()))
            return tuple(result)

    async def audit_ids():
        async with factory() as session:
            return set(
                await session.scalars(select(AuditEvent.id).where(AuditEvent.tenant_id == tenant))
            )

    async def assert_denial(response, *, actor, operation, reason, resource, local=False):
        correlation = UUID(
            response.headers["X-Correlation-ID"] if local else response.json()["correlation_id"]
        )
        async with factory() as session:
            row = (
                await session.scalars(
                    select(AuditEvent).where(
                        AuditEvent.tenant_id == tenant,
                        AuditEvent.correlation_id == correlation,
                    )
                )
            ).one()
            assert row.actor == actor and row.action == operation
            assert row.resource_type == "goal" and row.resource_id == resource
            assert row.outcome == "rejected" and row.reason_code == reason
            assert row.details == {}
            return row.id

    async def set_membership(status):
        async with factory.begin() as session:
            await session.execute(
                text(
                    "UPDATE identity.memberships SET status = :status "
                    "WHERE tenant_id = :tenant AND user_id = :user"
                ),
                {"status": status, "tenant": tenant, "user": user},
            )

    def headers(key, revision=None):
        result = {
            "Authorization": "Bearer fixture-token",
            "X-AEO-Tenant": str(tenant),
            "Idempotency-Key": key,
        }
        if revision is not None:
            result["If-Match"] = f'"{revision}"'
        return result

    try:
        async with factory.begin() as session:
            session.add(
                Organization(id=tenant, slug=f"goal-audit-{tenant.hex}", name="Audit fixture")
            )
            session.add(User(id=user, email=f"{user}@fixture.invalid", display_name="Owner"))
            await session.flush()
            session.add(OIDCIdentity(issuer=issuer, subject=subject, user_id=user))
            session.add(
                Asset(
                    id=asset,
                    tenant_id=tenant,
                    asset_type="repository",
                    name="Fixture",
                    canonical_ref=f"https://fixture.invalid/{asset}",
                    status="active",
                )
            )
            await session.flush()
            await session.execute(
                text(
                    "INSERT INTO identity.memberships (id, tenant_id, user_id, role) "
                    "VALUES (:id, :tenant, :user, 'member')"
                ),
                {"id": uuid4(), "tenant": tenant, "user": user},
            )
            await session.execute(
                text(
                    "INSERT INTO identity.asset_acl (id, tenant_id, asset_id, principal_type, principal_id, permission) "
                    "VALUES (:id, :tenant, :asset, 'human_user', :user, 'repo_read')"
                ),
                {"id": uuid4(), "tenant": tenant, "asset": asset, "user": user},
            )

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://fixture"
        ) as client:
            # Install a test-only local observer context pointing at this real,
            # isolated fixture org. The production local tenant is untouched.
            with monkeypatch.context() as local:
                local.setattr(
                    auth,
                    "get_settings",
                    lambda: Settings(
                        _env_file=None,
                        environment="local",
                        auth_mode="local_observer",
                    ),
                )
                context = auth.AccessContext(tenant)
                local.setattr(auth, "LOCAL_ACCESS", context)
                local.setattr(goal_routes, "LOCAL_ACCESS", context)
                before = await snapshot()
                prior_audits = await audit_ids()
                recorded = set()
                guessed = f"/v1/goals/{uuid4()}"
                for method, url, operation in (
                    ("POST", "/v1/goals", "goal.create"),
                    ("PATCH", guessed, "goal.replace_charter"),
                    ("POST", guessed + "/reopen", "goal.reopen"),
                    ("POST", guessed + "/activate", "goal.activate"),
                ):
                    response = await client.request(
                        method,
                        url,
                        json={"spec": charter},
                        headers={
                            "Idempotency-Key": str(uuid4()),
                            "If-Match": '"1"',
                            "X-User-Id": str(user),
                            "X-Tenant-Id": str(absent_tenant),
                        },
                    )
                    assert response.status_code == 401
                    recorded.add(
                        await assert_denial(
                            response,
                            actor="anonymous:local_observer",
                            operation=operation,
                            reason="goal_owner_missing",
                            resource="uncreated" if operation == "goal.create" else "unattributed",
                            local=True,
                        )
                    )
                assert len(recorded) == 4
                assert await snapshot() == before
                assert await audit_ids() == prior_audits | recorded
                response = await client.post(
                    "/v1/goals", json={"spec": charter}, headers={"X-AEO-Tenant": str(tenant)}
                )
                assert response.status_code == 401 and "X-Correlation-ID" not in response.headers
                assert await audit_ids() == prior_audits | recorded
                # A missing configured local organization is not auto-created.
                missing_context = auth.AccessContext(absent_tenant)
                local.setattr(auth, "LOCAL_ACCESS", missing_context)
                local.setattr(goal_routes, "LOCAL_ACCESS", missing_context)
                response = await client.post("/v1/goals", json={"spec": charter})
                assert response.status_code == 401 and "X-Correlation-ID" not in response.headers
                async with factory() as session:
                    assert await session.get(Organization, absent_tenant) is None

            monkeypatch.setattr(
                auth,
                "get_settings",
                lambda: Settings(
                    _env_file=None,
                    environment="shared",
                    auth_mode="oidc",
                ),
            )

            async def introspect(token, _settings):
                assert token == "fixture-token"
                return issuer, subject

            monkeypatch.setattr(auth, "introspect_token", introspect)
            prior_audits = await audit_ids()
            assert (await client.post("/v1/goals", json={"spec": charter})).status_code == 401
            assert (
                await client.post(
                    "/v1/goals",
                    json={"spec": charter},
                    headers={
                        **headers("unknown"),
                        "X-AEO-Tenant": str(absent_tenant),
                    },
                )
            ).status_code == 403
            assert await audit_ids() == prior_audits
            async with factory() as session:
                assert not list(
                    await session.scalars(
                        select(AuditEvent.id).where(AuditEvent.tenant_id == absent_tenant)
                    )
                )

            created = await client.post(
                "/v1/goals", json={"spec": charter}, headers=headers("create")
            )
            assert created.status_code == 201, created.text
            goal_id = UUID(created.json()["metadata"]["id"])
            url = f"/v1/goals/{goal_id}"
            validating = await client.post(url + "/validate", headers=headers("validate", 1))
            assert validating.status_code == 200
            measurement_now = datetime.now(UTC)
            async with factory.begin() as session:
                measured = await record_goal_measurement(
                    session,
                    tenant,
                    goal_id,
                    MeasurementSample(
                        metric_id="availability",
                        goal_version=1,
                        measured_at=measurement_now - timedelta(seconds=1),
                        source="otel://fixture/availability",
                        window="30d",
                        value=0.999,
                        sample_count=10,
                    ),
                    now=measurement_now,
                )
            revision = measured["row_version"]
            assert measured["health"]["healthy"]
            assert measured["status"]["lifecycle"] == "validating"
            before = await snapshot()

            # The real resource server verifies identity. Revoke membership in
            # the precise gap before the mutation's second membership check.
            async def verified_then_revoke(request: Request):
                access = await auth.get_access_context(request)
                assert access == auth.AccessContext(tenant, user)
                await set_membership("revoked")
                return access

            app.dependency_overrides[auth.get_access_context] = verified_then_revoke
            try:
                denied = await client.post(
                    url + "/activate", headers=headers("denied-activate", revision)
                )
                assert denied.status_code == 403
                await assert_denial(
                    denied,
                    actor=f"human_user:{user}",
                    operation="goal.activate",
                    reason="goal_owner_not_authorized",
                    resource=str(goal_id),
                )
                assert await snapshot() == before
                # The next request starts after revocation, so the resource
                # server cannot establish a tenant/member context at all.
                app.dependency_overrides.pop(auth.get_access_context)
                prior_audits = await audit_ids()
                unverified = await client.post(
                    url + "/activate", headers=headers("denied-before-auth", revision)
                )
                assert unverified.status_code == 403
                assert await audit_ids() == prior_audits
                assert await snapshot() == before
            finally:
                app.dependency_overrides.pop(auth.get_access_context, None)
                await set_membership("active")

            # Revoke in the gap between the route precheck and cached-response
            # authorization. The service's actual owner check remains intact.
            with monkeypatch.context() as race:
                real_check = goal_routes.require_active_member

                async def checked_then_revoke(session, principal):
                    await real_check(session, principal)
                    await set_membership("revoked")

                race.setattr(goal_routes, "require_active_member", checked_then_revoke)
                try:
                    denied = await client.post(
                        "/v1/goals", json={"spec": charter}, headers=headers("create")
                    )
                    assert denied.status_code == 403
                    assert (
                        "metadata" not in denied.json()
                        and "Idempotency-Replayed" not in denied.headers
                    )
                    await assert_denial(
                        denied,
                        actor=f"human_user:{user}",
                        operation="goal.create",
                        reason="goal_owner_not_authorized",
                        resource="uncreated",
                    )
                    assert await snapshot() == before
                finally:
                    await set_membership("active")

            replay = await client.post(
                "/v1/goals", json={"spec": charter}, headers=headers("create")
            )
            assert replay.status_code == 201 and replay.json() == created.json()
            assert replay.headers["Idempotency-Replayed"] == "true"
            assert await snapshot() == before
    finally:
        async with factory.begin() as session:
            await session.execute(
                text("DELETE FROM identity.oidc_identities WHERE user_id = :user"), {"user": user}
            )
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
                    text(f"DELETE FROM {table} WHERE tenant_id = :tenant"), {"tenant": tenant}
                )
            await session.execute(
                text("DELETE FROM identity.users WHERE id = :user"), {"user": user}
            )
            await session.execute(
                text("DELETE FROM identity.organizations WHERE id = :tenant"), {"tenant": tenant}
            )
        await engine.dispose()
