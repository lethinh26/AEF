"""Manual mission proposal HTTP contract against a disposable database."""

import os
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from aeo_api.auth import AccessContext, get_access_context
from aeo_api.routes.governance import router as governance_router
from aeo_api.routes.missions import router
from aeo_contracts.goals import GoalSpec
from aeo_platform.db import get_session
from aeo_platform.goal_models import GoalMeasurement, GoalVersion
from aeo_platform.models import Asset, Goal, Organization, User
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DATABASE_URL = os.getenv("AEO_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="Requires disposable PostgreSQL")


@pytest.mark.asyncio
async def test_mission_proposal_owner_replay_and_revocation():
    tenant, owner, other, goal, asset, mission_id = (uuid4() for _ in range(6))
    engine = create_async_engine(DATABASE_URL, hide_parameters=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    charter = GoalSpec(
        objective="Observe CI",
        asset_scope=(str(asset),),
        horizon=date(2027, 12, 31),
        measures=(
            {
                "id": "ci_rate",
                "sli": "CI success",
                "target": 0.9,
                "window": "7d",
                "source": "fixture",
                "min_sample_size": 1,
            },
        ),
        guardrails=(
            {
                "kind": "metric_threshold",
                "id": "ci_floor",
                "metric_id": "ci_rate",
                "comparison": "gte",
                "threshold": 0.5,
            },
        ),
        autonomy_profile="branch_only",
        spending={"usd_per_month": 5.0, "usd_per_mission": 1.0},
        stop_conditions=("Stop when blocked",),
    )
    spec = {
        "id": str(mission_id),
        "tenant_id": str(tenant),
        "goal_id": str(goal),
        "goal_version": 1,
        "type": "REPAIR",
        "objective": "Repair isolated regression",
        "target": {
            "asset_id": str(asset),
            "base_commit": "a" * 40,
            "base_branch": "main",
            "branch": "aeo/fixture",
        },
        "acceptance": [
            {"id": "regression", "kind": "test", "verifier_ref": "ci:regression", "required": True}
        ],
        "constraints": {
            "protected_paths": [".env*"],
            "forbidden_actions": ["deploy.production"],
            "max_changed_files": 2,
        },
        "resources": {
            "max_cost_microusd": 1000000,
            "max_steps": 10,
            "max_model_requests": 10,
            "max_elapsed_seconds": 600,
            "max_repair_cycles": 1,
        },
        "permissions": {
            "mode": "branch_only",
            "requested_actions": [
                "git.read_file",
                "sandbox.apply_patch",
                "sandbox.run_tests",
                "git.create_pr",
            ],
        },
        "outcome_measurement": {"metric_refs": ["ci_rate"], "observation_window": "7d"},
        "delivery": "pull_request",
        "human_contact_id": str(owner),
    }
    app = FastAPI()
    app.include_router(router)
    app.include_router(governance_router)
    access = AccessContext(tenant, owner)
    app.dependency_overrides[get_access_context] = lambda: access

    async def fixture_session():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_session] = fixture_session
    key = str(uuid4())
    headers = {"Idempotency-Key": key}
    url = f"/v1/missions/{mission_id}"
    try:
        async with factory.begin() as session:
            session.add(Organization(id=tenant, slug=f"mission-http-{tenant.hex}", name="Fixture"))
            session.add_all(
                [
                    User(id=user, email=f"{user}@fixture.invalid", display_name="Fixture")
                    for user in (owner, other)
                ]
            )
            await session.flush()
            for user in (owner, other):
                await session.execute(
                    text(
                        "INSERT INTO identity.memberships (id,tenant_id,user_id,role) "
                        "VALUES (:id,:tenant,:user,'member')"
                    ),
                    {"id": uuid4(), "tenant": tenant, "user": user},
                )
            session.add(Goal(id=goal, tenant_id=tenant, owner_id=owner, status="draft"))
            session.add(
                Asset(
                    id=asset,
                    tenant_id=tenant,
                    asset_type="repository",
                    name="Fixture",
                    canonical_ref=f"fixture/{asset}",
                )
            )
            await session.flush()
            session.add(
                GoalVersion(
                    tenant_id=tenant,
                    goal_id=goal,
                    version=1,
                    spec=charter.model_dump(mode="json"),
                    created_by=owner,
                )
            )
            await session.execute(
                text(
                    "INSERT INTO identity.asset_acl (id,tenant_id,asset_id,principal_type,principal_id,permission) "
                    "VALUES (:id,:tenant,:asset,'human_user',:user,'repo_read')"
                ),
                {"id": uuid4(), "tenant": tenant, "asset": asset, "user": owner},
            )
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://fixture"
        ) as client:
            access = AccessContext(tenant, None)
            assert (
                await client.post("/v1/missions", json=spec, headers=headers)
            ).status_code == 401
            access = AccessContext(tenant, other)
            assert (
                await client.post("/v1/missions", json=spec, headers=headers)
            ).status_code == 403
            access = AccessContext(tenant, owner)
            response = await client.post("/v1/missions", json=spec, headers=headers)
            assert response.status_code == 201, response.text
            assert response.json()["state"] == "PROPOSED" and response.headers["etag"] == '"1"'
            listed = await client.get("/v1/missions")
            assert listed.status_code == 200
            assert [item["spec"]["id"] for item in listed.json()["items"]] == [str(mission_id)]
            replay = await client.post("/v1/missions", json=spec, headers=headers)
            assert replay.status_code == 201 and replay.headers["idempotency-replayed"] == "true"
            revised = {**spec, "objective": "Investigate isolated regression"}
            change_headers = {"Idempotency-Key": str(uuid4()), "If-Match": '"1"'}
            changed = await client.patch(url, json=revised, headers=change_headers)
            assert changed.status_code == 200, changed.text
            assert changed.headers["etag"] == '"2"'
            assert (
                await client.patch(
                    url, json=spec, headers={"Idempotency-Key": str(uuid4()), "If-Match": '"1"'}
                )
            ).status_code == 412
            ledger = await client.get(url + "/ledger")
            assert ledger.status_code == 200
            assert [item["sequence"] for item in ledger.json()["events"]] == [1, 2]
            access = AccessContext(tenant, other)
            assert (await client.get(url)).status_code == 404
            assert (await client.get("/v1/missions")).json() == {"items": []}
            assert (await client.get("/v1/governance")).status_code == 403
            assert (
                await client.post(
                    url + "/cancel",
                    headers={
                        "Idempotency-Key": str(uuid4()),
                        "If-Match": '"2"',
                    },
                )
            ).status_code == 403
            access = AccessContext(tenant, owner)
            # Provision explicit tenant policy and live goal evidence as a
            # synthetic administrator. Nothing is granted by default.
            runtime = uuid4()
            now = datetime.now(UTC)
            scope = {
                "asset_ids": [str(asset)],
                "actions": spec["permissions"]["requested_actions"],
                "environments": ["sandbox"],
                "data_classes": ["internal"],
                "base_branches": ["main"],
                "max_risk": "R1",
                "max_autonomy": "A2",
            }
            policy = {
                "organization_scope": scope,
                "assets": [
                    {
                        "asset_id": str(asset),
                        "scope": scope,
                        "data_class": "internal",
                        "protected_paths": [".env*"],
                    }
                ],
            }
            policy_headers = {"Idempotency-Key": str(uuid4()), "If-Match": '"0"'}
            assert (
                await client.put("/v1/governance/policy", json=policy, headers=policy_headers)
            ).status_code == 403
            async with factory.begin() as session:
                await session.execute(
                    text(
                        "UPDATE identity.memberships SET role='admin' WHERE tenant_id=:tenant AND user_id=:user"
                    ),
                    {"tenant": tenant, "user": owner},
                )
                await session.execute(
                    text(
                        "UPDATE planning.goals SET status='active',last_reviewed_at=:now WHERE id=:goal"
                    ),
                    {"goal": goal, "now": now},
                )
                session.add(
                    GoalMeasurement(
                        id=uuid4(),
                        tenant_id=tenant,
                        goal_id=goal,
                        goal_version=1,
                        metric_key="ci_rate",
                        measured_at=now - timedelta(seconds=1),
                        source_ref="fixture",
                        observed_value={"window": "7d", "value": 0.95, "sample_count": 3},
                    )
                )
                for permission in ("repo_read", "branch_write", "run_tests", "create_pr"):
                    await session.execute(
                        text(
                            "INSERT INTO identity.asset_acl "
                            "(id,tenant_id,asset_id,principal_type,principal_id,permission) "
                            "VALUES (:id,:tenant,:asset,'agent_run',:principal,:permission)"
                        ),
                        {
                            "id": uuid4(),
                            "tenant": tenant,
                            "asset": asset,
                            "principal": runtime,
                            "permission": permission,
                        },
                    )
            published = await client.put(
                "/v1/governance/policy", json=policy, headers=policy_headers
            )
            assert published.status_code == 200, published.text
            assert published.json()["policy_version"] == 1
            duplicate = await client.put(
                "/v1/governance/policy", json=policy, headers=policy_headers
            )
            assert duplicate.status_code == 200
            assert duplicate.headers["idempotency-replayed"] == "true"
            assert (
                await client.put(
                    "/v1/governance/policy",
                    json=policy,
                    headers={
                        "Idempotency-Key": str(uuid4()),
                        "If-Match": '"0"',
                    },
                )
            ).status_code == 412
            warrant = {
                "id": str(mission_id),
                "tenant_id": str(tenant),
                "goal_id": str(goal),
                "goal_version": 1,
                "principal": {"id": str(runtime), "type": "agent_run", "tenant_id": str(tenant)},
                "version": 1,
                "policy_version": 1,
                "plan_version": 2,
                "status": "PROPOSED",
                "valid_from": (now - timedelta(seconds=10)).isoformat(),
                "expires_at": (now + timedelta(minutes=15)).isoformat(),
                "scope": scope,
                "base_commit": spec["target"]["base_commit"],
                "branch": spec["target"]["branch"],
                "base_branch": "main",
                "protected_paths": spec["constraints"]["protected_paths"],
                "forbidden_actions": spec["constraints"]["forbidden_actions"],
            }
            grant_headers = {"Idempotency-Key": str(uuid4()), "If-Match": '"2"'}
            granted = await client.post(url + "/authorize", json=warrant, headers=grant_headers)
            assert granted.status_code == 200, granted.text
            assert granted.json()["state"] == "APPROVED"
            assert granted.json()["eligibility"]["outcome"] == "ALLOW"
            assert granted.headers["etag"] == '"4"'
            repeated = await client.post(url + "/authorize", json=warrant, headers=grant_headers)
            assert repeated.status_code == 200
            assert repeated.headers["idempotency-replayed"] == "true"
            assert len((await client.get(url + "/ledger")).json()["events"]) == 4
            audit = await client.get("/v1/audit")
            assert audit.status_code == 200
            assert all("details" not in entry for entry in audit.json()["items"])
            async with factory.begin() as session:
                await session.execute(
                    text("DELETE FROM identity.asset_acl WHERE tenant_id=:tenant"),
                    {"tenant": tenant},
                )
            assert (await client.get(url)).status_code == 404
            assert (await client.get("/v1/missions")).json() == {"items": []}
            assert (
                await client.post("/v1/missions", json=spec, headers=headers)
            ).status_code == 403
            # Owner may stop an inaccessible mission; the cancel response
            # contains no mission spec, and must not claim compensation done.
            cancel_headers = {"Idempotency-Key": str(uuid4()), "If-Match": '"4"'}
            cancelled = await client.post(url + "/cancel", headers=cancel_headers)
            assert cancelled.status_code == 200, cancelled.text
            assert cancelled.json() == {
                "id": str(mission_id),
                "state": "CANCEL_REQUESTED",
                "row_version": 5,
            }
            repeated = await client.post(url + "/cancel", headers=cancel_headers)
            assert repeated.status_code == 200
            assert repeated.headers["idempotency-replayed"] == "true"
            controls = (await client.get("/v1/governance")).json()["controls"]
            assert any(
                c["mode"] == "REVOKE" and c["scope"]["mission_id"] == str(mission_id)
                for c in controls
            )
    finally:
        async with factory.begin() as session:
            for table in (
                "security.authority_controls",
                "security.action_permits",
                "security.approvals",
                "security.warrants",
                "security.policy_decisions",
                "security.tenant_authority",
                "security.policy_versions",
                "infra.outbox_events",
                "infra.audit_events",
                "infra.idempotency_keys",
                "missions.mission_events",
                "missions.checkpoints",
                "missions.mission_versions",
                "missions.missions",
                "planning.goal_measurements",
                "planning.goal_versions",
                "planning.goals",
                "identity.asset_acl",
                "identity.memberships",
                "identity.assets",
            ):
                await session.execute(
                    text(f"DELETE FROM {table} WHERE tenant_id=:tenant"), {"tenant": tenant}
                )
            await session.execute(
                text("DELETE FROM identity.users WHERE id IN (:owner,:other)"),
                {"owner": owner, "other": other},
            )
            await session.execute(
                text("DELETE FROM identity.organizations WHERE id=:tenant"), {"tenant": tenant}
            )
        await engine.dispose()
