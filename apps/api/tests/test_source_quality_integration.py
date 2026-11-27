"""Exact source scope and cursor reporting against the authorized fixture DB."""

import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from aeo_api.auth import AccessContext, get_access_context
from aeo_api.main import create_app
from aeo_api.source_quality import COLLECTIONS
from aeo_platform.db import get_session
from aeo_platform.models import (
    Asset,
    Observation,
    Organization,
    SourceConnection,
    SourceCursor,
    User,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DATABASE_URL = os.getenv("AEO_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(DATABASE_URL is None, reason="Set AEO_TEST_DATABASE_URL")


@pytest.mark.asyncio
async def test_quality_is_source_and_acl_scoped_and_never_invents_freshness():
    (
        tenant,
        foreign,
        user,
        asset,
        denied,
        other,
        source_id,
        sibling,
        denied_source,
        foreign_source,
    ) = (uuid4() for _ in range(10))
    now = datetime.now(UTC) - timedelta(seconds=10)
    engine = create_async_engine(DATABASE_URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    source_key = "github:fixture/main"
    cursor_id = uuid4()
    try:
        async with factory.begin() as session:
            session.add_all(
                [Organization(id=t, slug=t.hex, name="fixture") for t in (tenant, foreign)]
                + [User(id=user, email=f"{user}@fixture.invalid", display_name="fixture")]
            )
            await session.flush()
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
                    for a, t in ((asset, tenant), (denied, tenant), (other, foreign))
                ]
            )
            await session.flush()
            await session.execute(
                text(
                    "INSERT INTO identity.asset_acl "
                    "(id, tenant_id, asset_id, principal_type, principal_id, permission) "
                    "VALUES (:id, :tenant, :asset, 'human_user', :user, 'read')"
                ),
                {"id": uuid4(), "tenant": tenant, "asset": asset, "user": user},
            )
            session.add_all(
                [
                    SourceConnection(
                        id=s,
                        tenant_id=t,
                        asset_id=a,
                        provider="github",
                        external_id=repo,
                        canonical_url=f"https://github.com/{repo}",
                        next_sync_at=now + timedelta(seconds=900),
                        last_sync_completed_at=now if s == source_id else None,
                        sync_interval_seconds=900,
                    )
                    for s, t, a, repo in (
                        (source_id, tenant, asset, "fixture/main"),
                        (sibling, tenant, asset, "fixture/other"),
                        (denied_source, tenant, denied, "fixture/denied"),
                        (foreign_source, foreign, other, "fixture/main"),
                    )
                ]
            )
            session.add(
                SourceCursor(
                    id=cursor_id,
                    tenant_id=tenant,
                    source_key=source_key,
                    cursor={
                        "schema_version": 2,
                        "last_synced_at": now.isoformat(),
                        "resource_watermarks": dict.fromkeys(COLLECTIONS, now.isoformat()),
                        "collection_counts": {
                            key: 3 if key == "workflow_runs" else 0 for key in COLLECTIONS
                        },
                        "last_snapshot_count": 4,
                        "last_inserted_count": 2,
                        "last_duplicate_count": 2,
                        "private_extra": "must-not-be-returned",
                    },
                )
            )
            for t, a, key, occurred, observed, classification, status in [
                (
                    tenant,
                    asset,
                    source_key,
                    now - timedelta(seconds=10),
                    now,
                    "internal",
                    "accepted",
                ),
                (
                    tenant,
                    asset,
                    source_key,
                    now - timedelta(seconds=100),
                    now,
                    "public",
                    "accepted",
                ),
                (tenant, asset, source_key, None, now, "internal", "accepted"),
                (
                    tenant,
                    asset,
                    source_key,
                    now + timedelta(seconds=1),
                    now,
                    "internal",
                    "accepted",
                ),
                (tenant, asset, source_key, now, now + timedelta(days=1), "internal", "accepted"),
                (tenant, asset, source_key, now - timedelta(days=2), now, "restricted", "accepted"),
                (
                    tenant,
                    asset,
                    "github:fixture/other",
                    now - timedelta(days=3),
                    now,
                    "internal",
                    "accepted",
                ),
                (tenant, denied, source_key, now - timedelta(days=4), now, "internal", "accepted"),
                (foreign, other, source_key, now - timedelta(days=5), now, "public", "accepted"),
                (tenant, asset, source_key, now - timedelta(days=6), now, "internal", "rejected"),
            ]:
                identifier = uuid4()
                session.add(
                    Observation(
                        id=identifier,
                        tenant_id=t,
                        asset_id=a,
                        source_key=key,
                        source_event_id=str(identifier),
                        event_type="github.workflow_run.observed",
                        occurred_at=occurred,
                        observed_at=observed,
                        classification=classification,
                        status=status,
                    )
                )
        app = create_app()

        async def fixture_session():
            async with factory() as session:
                yield session

        app.dependency_overrides[get_session] = fixture_session
        app.dependency_overrides[get_access_context] = lambda: AccessContext(tenant, user)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://fixture"
        ) as client:
            path = f"/v1/sources/{source_id}/quality"
            response = await client.get(path)
            assert response.status_code == 200, response.text
            assert response.headers["cache-control"] == "no-store"
            body = response.json()
            assert body["source_id"] == str(source_id)
            assert body["poll"]["status"] == "valid"
            assert body["poll"]["receipt"]["duplicate_fraction"] == 0.5
            assert "must-not-be-returned" not in response.text
            assert body["freshness"]["status"] == "recent"
            assert body["completeness_verified"] is False
            assert body["lag"] == {
                "sample_limit": 200,
                "sample_size": 5,
                "sample_truncated": False,
                "valid_lag_count": 2,
                "missing_event_time_count": 1,
                "invalid_time_count": 2,
                "p50_seconds": 10.0,
                "p95_seconds": 100.0,
            }
            for hidden in (denied_source, foreign_source, uuid4()):
                assert (await client.get(f"/v1/sources/{hidden}/quality")).status_code == 404
            empty = await client.get(f"/v1/sources/{sibling}/quality")
            assert empty.json()["poll"]["receipt"] is None
            assert empty.json()["freshness"]["status"] == "never_polled"
            assert empty.json()["lag"]["sample_size"] == 1
            visible = await client.get(f"/v1/observations?source_id={source_id}")
            assert visible.status_code == 200
            assert all(o["source_key"] == source_key for o in visible.json()["observations"])
            assert visible.json()["count"] == 6
            async with factory.begin() as session:
                cursor = await session.get(SourceCursor, cursor_id)
                cursor.cursor = {**cursor.cursor, "schema_version": 3}
            response = await client.get(path)
            assert response.json()["poll"] == {"status": "unsupported_schema", "receipt": None}
            assert response.json()["freshness"]["status"] == "unavailable"
            async with factory.begin() as session:
                await session.execute(
                    text("DELETE FROM identity.asset_acl WHERE tenant_id = :tenant"),
                    {"tenant": tenant},
                )
            assert (await client.get(path)).status_code == 404
    finally:
        async with factory.begin() as session:
            for table in (
                "world.observations",
                "world.source_cursors",
                "world.source_connections",
                "identity.asset_acl",
                "identity.assets",
            ):
                await session.execute(
                    text(f"DELETE FROM {table} WHERE tenant_id IN (:tenant, :foreign)"),
                    {"tenant": tenant, "foreign": foreign},
                )
            await session.execute(
                text("DELETE FROM identity.users WHERE id = :user"), {"user": user}
            )
            await session.execute(
                text("DELETE FROM identity.organizations WHERE id IN (:tenant, :foreign)"),
                {"tenant": tenant, "foreign": foreign},
            )
        await engine.dispose()
