"""Exercise the actual mounted routes against an isolated PostgreSQL database."""

import os
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from aeo_api import auth
from aeo_api.main import create_app
from aeo_platform.config import Settings
from aeo_platform.db import get_session
from aeo_platform.identity_models import OIDCIdentity
from aeo_platform.models import (
    Asset,
    Claim,
    ClaimEvidence,
    Observation,
    Opportunity,
    OpportunityEvidence,
    Organization,
    User,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DATABASE_URL = os.getenv("AEO_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(DATABASE_URL is None, reason="Set AEO_TEST_DATABASE_URL")


@pytest.mark.asyncio
async def test_authenticated_tenant_and_asset_acl_precede_read_and_aggregate(monkeypatch):
    tenant, foreign, user, allowed, denied, other = (uuid4() for _ in range(6))
    visible_obs, denied_obs, foreign_obs, restricted_obs = (uuid4() for _ in range(4))
    visible_claim, mixed_claim, visible_op, mixed_op = (uuid4() for _ in range(4))
    issuer = "https://identity.example.invalid"
    subject = str(uuid4())
    now = datetime.now(UTC)
    engine = create_async_engine(DATABASE_URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory.begin() as session:
            session.add_all(
                [Organization(id=t, slug=t.hex, name="fixture") for t in (tenant, foreign)]
                + [User(id=user, email=f"{user}@fixture.invalid", display_name="fixture")]
            )
            await session.flush()
            session.add(OIDCIdentity(issuer=issuer, subject=subject, user_id=user))
            session.add_all(
                [
                    Asset(
                        id=a,
                        tenant_id=t,
                        asset_type="repository",
                        name=str(a),
                        canonical_ref=f"https://example.invalid/{a}",
                        status="active",
                    )
                    for a, t in ((allowed, tenant), (denied, tenant), (other, foreign))
                ]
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
                    "INSERT INTO identity.asset_acl "
                    "(id, tenant_id, asset_id, principal_type, principal_id, permission) "
                    "VALUES (:id, :tenant, :asset, 'human_user', :user, 'read')"
                ),
                {"id": uuid4(), "tenant": tenant, "asset": allowed, "user": user},
            )
            session.add_all(
                [
                    Observation(
                        id=o,
                        tenant_id=t,
                        asset_id=a,
                        source_key="fixture",
                        source_event_id=str(o),
                        event_type="fixture.event",
                        observed_at=now,
                        classification=c,
                    )
                    for o, t, a, c in (
                        (visible_obs, tenant, allowed, "internal"),
                        (denied_obs, tenant, denied, "internal"),
                        (foreign_obs, foreign, other, "public"),
                        (restricted_obs, tenant, allowed, "restricted"),
                    )
                ]
            )
            session.add_all(
                [
                    Claim(
                        id=c,
                        tenant_id=tenant,
                        subject_ref=f"https://example.invalid/{allowed}",
                        predicate=str(c),
                        object_value="fixture",
                        confidence=1,
                        first_seen_at=now,
                        last_seen_at=now,
                    )
                    for c in (visible_claim, mixed_claim)
                ]
            )
            session.add_all(
                [
                    Opportunity(id=o, tenant_id=tenant, title="fixture", description="fixture")
                    for o in (visible_op, mixed_op)
                ]
            )
            await session.flush()
            session.add_all(
                [
                    ClaimEvidence(
                        id=uuid4(),
                        tenant_id=tenant,
                        claim_id=c,
                        observation_id=o,
                        evidence_role="supports",
                    )
                    for c, o in (
                        (visible_claim, visible_obs),
                        (mixed_claim, visible_obs),
                        (mixed_claim, denied_obs),
                    )
                ]
                + [
                    OpportunityEvidence(
                        id=uuid4(), tenant_id=tenant, opportunity_id=p, observation_id=o
                    )
                    for p, o in (
                        (visible_op, visible_obs),
                        (mixed_op, visible_obs),
                        (mixed_op, denied_obs),
                    )
                ]
            )
        monkeypatch.setattr(auth, "get_session_factory", lambda: factory)
        monkeypatch.setattr(
            auth,
            "get_settings",
            lambda: Settings(_env_file=None, environment="shared", auth_mode="oidc"),
        )

        async def introspect(token, _settings):
            assert token == "fixture-token"
            return issuer, subject

        monkeypatch.setattr(auth, "introspect_token", introspect)
        app = create_app()

        async def fixture_session():
            async with factory() as session:
                yield session

        app.dependency_overrides[get_session] = fixture_session
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://fixture"
        ) as client:
            assert (await client.get("/v1/world/assets")).status_code == 401
            headers = {"Authorization": "Bearer fixture-token", "X-AEO-Tenant": str(tenant)}
            assert (
                await client.get(
                    "/v1/world/assets", headers={**headers, "X-AEO-Tenant": str(foreign)}
                )
            ).status_code == 403
            assets = await client.get("/v1/world/assets", headers=headers)
            assert assets.status_code == 200, assets.text
            assert [a["id"] for a in assets.json()["assets"]] == [str(allowed)]
            assert assets.json()["assets"][0]["observation_count"] == 1
            assert assets.json()["assets"][0]["active_claim_count"] == 1
            claims = await client.get("/v1/world/claims", headers=headers)
            assert claims.status_code == 200, claims.text
            assert [c["id"] for c in claims.json()["claims"]] == [str(visible_claim)]
            obs = await client.get("/v1/observations", headers=headers)
            assert [o["id"] for o in obs.json()["observations"]] == [str(visible_obs)]
            assert (
                await client.get(f"/v1/observations/{denied_obs}", headers=headers)
            ).status_code == 404
            opportunities = await client.get("/v1/opportunities", headers=headers)
            assert opportunities.status_code == 200, opportunities.text
            assert [o["id"] for o in opportunities.json()["opportunities"]] == [str(visible_op)]
            assert opportunities.json()["local_observer"] is False
            sources = await client.get("/v1/sources", headers=headers)
            assert sources.status_code == 200
            assert sources.json()["local_observer"] is False
            assert sources.json()["sync_available"] is False
            overview = await client.get("/v1/overview", headers=headers)
            assert overview.json()["observations"] == 1
            assert overview.json()["opportunities_pending"] == 1
            assert (await client.get("/v1/goals", headers=headers)).json()["goals"] == []
            assert (
                await client.post("/v1/sources/github/sync", headers=headers)
            ).status_code == 403
            assert (
                await client.post("/v1/opportunities/recompute", headers=headers)
            ).status_code == 403
            assert (
                await client.post(
                    f"/v1/opportunities/{visible_op}/triage",
                    headers=headers,
                    json={"action": "accept", "reason": "fixture review"},
                )
            ).status_code == 403
            async with factory.begin() as session:
                await session.execute(
                    text("DELETE FROM identity.asset_acl WHERE tenant_id = :tenant"),
                    {"tenant": tenant},
                )
            assert (await client.get("/v1/world/assets", headers=headers)).json()["assets"] == []
            assert (await client.get("/v1/opportunities", headers=headers)).json()[
                "opportunities"
            ] == []
            async with factory.begin() as session:
                await session.execute(
                    text(
                        "UPDATE identity.memberships SET status = 'revoked' WHERE tenant_id = :tenant"
                    ),
                    {"tenant": tenant},
                )
            assert (await client.get("/v1/world/assets", headers=headers)).status_code == 403
    finally:
        async with factory.begin() as session:
            for table in (
                "analysis.opportunity_evidence",
                "analysis.opportunities",
                "world.claim_evidence",
                "world.claims",
                "world.observations",
                "identity.asset_acl",
                "identity.memberships",
                "identity.assets",
            ):
                await session.execute(
                    text(f"DELETE FROM {table} WHERE tenant_id IN (:tenant, :foreign)"),
                    {"tenant": tenant, "foreign": foreign},
                )
            await session.execute(
                text("DELETE FROM identity.oidc_identities WHERE user_id = :user"), {"user": user}
            )
            await session.execute(
                text("DELETE FROM identity.users WHERE id = :user"), {"user": user}
            )
            await session.execute(
                text("DELETE FROM identity.organizations WHERE id IN (:tenant, :foreign)"),
                {"tenant": tenant, "foreign": foreign},
            )
        await engine.dispose()
