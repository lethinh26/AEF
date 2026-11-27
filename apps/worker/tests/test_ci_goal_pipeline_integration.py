"""Actual PostgreSQL/S3 ingestion-to-Goal OS path with a controlled GitHub HTTP fixture."""

import hashlib
import os
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import boto3
import httpx
import pytest
from aeo_api.auth import AccessContext
from aeo_api.routes.sources import get_source_quality
from aeo_contracts.ci_metrics import CI_SUCCESS_SOURCE
from aeo_contracts.goals import GoalSpec
from aeo_github import GitHubClient
from aeo_platform.config import Settings
from aeo_platform.goal_collection import collect_goal_ci_measurements
from aeo_platform.goal_refresh import refresh_active_goals
from aeo_platform.goals import GoalPrincipal, create_goal, get_goal, goal_evidence, transition_goal
from aeo_platform.models import Asset, Observation, Organization, SourceConnection, User
from aeo_platform.object_store import ArtifactStore
from aeo_worker import github_sync
from botocore.config import Config
from fastapi import Response
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DATABASE_URL = os.getenv("AEO_TEST_DATABASE_URL")
S3_URL = os.getenv("AEO_TEST_S3_ENDPOINT")
pytestmark = pytest.mark.skipif(
    not DATABASE_URL or not S3_URL, reason="Set disposable PostgreSQL and S3 fixture endpoints"
)


@pytest.mark.asyncio
async def test_github_poll_to_goal_measurement_uses_real_artifacts_and_rechecks_source(monkeypatch):
    assert urlsplit(S3_URL).hostname in {"127.0.0.1", "localhost"}, "Use loopback fixture storage"
    tenant, owner, asset, source = (uuid4() for _ in range(4))
    slug = f"fixture/repo-{asset.hex}"
    principal = GoalPrincipal(tenant, owner)
    engine = create_async_engine(DATABASE_URL, hide_parameters=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    bucket = f"aeo-ci-{uuid4().hex}"
    s3 = boto3.client(
        "s3",
        endpoint_url=S3_URL,
        aws_access_key_id="aeo-fixture",
        aws_secret_access_key="disposable_fixture_only",
        region_name="us-east-1",
        config=Config(signature_version="s3v4", retries={"max_attempts": 1}),
    )
    s3.create_bucket(Bucket=bucket)
    store = ArtifactStore(bucket)
    monkeypatch.setattr("aeo_platform.object_store.get_s3_client", lambda: s3)
    monkeypatch.setattr(github_sync, "ArtifactStore", lambda: store)
    monkeypatch.setattr(github_sync, "LOCAL_ORGANIZATION_ID", tenant)
    monkeypatch.setattr(github_sync, "get_session_factory", lambda: factory)
    monkeypatch.setattr(
        github_sync,
        "get_settings",
        lambda: Settings(
            _env_file=None,
            github_token=None,
            github_repositories=[slug],
            github_public_repositories=[slug],
        ),
    )
    now = datetime.now(UTC)
    runs = [
        {
            "id": i,
            "run_attempt": 1,
            "name": "CI",
            "status": "completed",
            "conclusion": conclusion,
            "head_branch": "main",
            "created_at": (now - timedelta(hours=3)).isoformat(),
            "updated_at": (now - timedelta(hours=2)).isoformat(),
        }
        for i, conclusion in ((1, "success"), (2, "failure"), (3, "success"))
    ]

    def handler(request):
        assert request.method == "GET"
        assert "authorization" not in request.headers
        path = request.url.path
        if path == f"/repos/{slug}":
            return httpx.Response(
                200,
                json={
                    "id": 101,
                    "full_name": slug,
                    "private": False,
                    "default_branch": "main",
                    "updated_at": now.isoformat(),
                },
            )
        if path.endswith("/actions/runs"):
            return httpx.Response(200, json={"workflow_runs": runs, "total_count": len(runs)})
        return httpx.Response(200, json=[])

    monkeypatch.setattr(
        github_sync,
        "GitHubClient",
        lambda token: GitHubClient(
            token,
            transport=httpx.MockTransport(handler),
        ),
    )
    try:
        async with factory.begin() as session:
            session.add(Organization(id=tenant, slug=tenant.hex, name="CI fixture"))
            session.add(
                User(id=owner, email=f"{owner.hex}@fixture.invalid", display_name="Fixture owner")
            )
            await session.flush()
            session.add(
                Asset(
                    id=asset,
                    tenant_id=tenant,
                    asset_type="repository",
                    name="Fixture",
                    canonical_ref=f"https://github.com/{slug}",
                )
            )
            await session.flush()
            session.add(
                SourceConnection(
                    id=source,
                    tenant_id=tenant,
                    asset_id=asset,
                    provider="github",
                    external_id=slug,
                    canonical_url=f"https://github.com/{slug}",
                    next_sync_at=now,
                )
            )
            await session.execute(
                text(
                    "INSERT INTO identity.memberships (id,tenant_id,user_id,role) VALUES (:id,:t,:u,'owner')"
                ),
                {"id": uuid4(), "t": tenant, "u": owner},
            )
            await session.execute(
                text(
                    "INSERT INTO identity.asset_acl (id,tenant_id,asset_id,principal_type,principal_id,permission) "
                    "VALUES (:id,:t,:a,'human_user',:u,'repo_read')"
                ),
                {"id": uuid4(), "t": tenant, "a": asset, "u": owner},
            )
            spec = GoalSpec(
                objective="Improve CI reliability",
                asset_scope=(str(asset),),
                horizon=now.date() + timedelta(days=180),
                measures=tuple(
                    {
                        "id": f"ci_{window}",
                        "sli": "Successful completed latest attempts / completed runs",
                        "target": 0.95,
                        "window": window,
                        "source": CI_SUCCESS_SOURCE,
                        "min_sample_size": 3,
                    }
                    for window in ("1d", "7d")
                ),
                guardrails=(
                    {
                        "kind": "metric_threshold",
                        "id": "ci_floor",
                        "metric_id": "ci_1d",
                        "comparison": "gte",
                        "threshold": 0.6,
                    },
                ),
                autonomy_profile="branch_only",
                spending={"usd_per_month": 10, "usd_per_mission": 1},
                stop_conditions=("source_stale",),
            )
            created = await create_goal(session, principal, spec, now=now)
            goal_id = UUID(created["metadata"]["id"])
        assert not created["health"]["healthy"]
        await github_sync.handle_github_sync({"source_connection_id": str(source)})
        async with factory() as session:
            quality = await get_source_quality(
                source, session, Response(), AccessContext(tenant, owner)
            )
            assert quality["poll"]["status"] == "valid"
            assert quality["poll"]["receipt"]["fetched"] == 4
            assert quality["poll"]["receipt"]["inserted"] == 4
            assert quality["poll"]["receipt"]["collection_counts"]["repository_snapshot"] == 1
            assert quality["lag"]["valid_lag_count"] == 4
        sweep = await collect_goal_ci_measurements(
            factory, now=datetime.now(UTC), tenant_scope=tenant
        )
        assert sweep.recorded == 2 and sweep.failed == 0
        async with factory.begin() as session:
            current = await get_goal(session, principal, goal_id, now=datetime.now(UTC))
            assert current["health"]["healthy"]
            assert all(
                m["sample_count"] == 3 and m["value"] == pytest.approx(2 / 3)
                for m in current["health"]["measurements"]
            )
            current = await transition_goal(
                session,
                principal,
                goal_id,
                "validate",
                expected_row_version=current["row_version"],
                now=datetime.now(UTC),
            )
            current = await transition_goal(
                session,
                principal,
                goal_id,
                "activate",
                expected_row_version=current["row_version"],
                now=datetime.now(UTC),
            )
            assert current["health"]["write_eligible"]
            evidence = await goal_evidence(session, principal, goal_id, now=datetime.now(UTC))
            assert len(evidence["measurement_evidence"]) == 2
            pop = evidence["measurement_evidence"][0]["ci_evidence"]["sources"][0]
            assert pop["total"] == 3 and pop["successful"] == 2
            for identity in pop["observation_ids"]:
                obs = await session.get(Observation, UUID(identity))
                body = await store.get_bytes(obs.payload_ref.removeprefix("artifact://"))
                assert obs.payload_digest == "sha256:" + hashlib.sha256(body).hexdigest()
        replay = await collect_goal_ci_measurements(
            factory, now=datetime.now(UTC), tenant_scope=tenant
        )
        assert replay.recorded == 0
        # A newer successful poll changes BOTH metric windows, in one coherent batch.
        runs[1] = {
            **runs[1],
            "run_attempt": 2,
            "conclusion": "success",
            "updated_at": datetime.now(UTC).isoformat(),
        }
        await github_sync.handle_github_sync({"source_connection_id": str(source)})
        async with factory() as session:
            quality = await get_source_quality(
                source, session, Response(), AccessContext(tenant, owner)
            )
            assert quality["poll"]["status"] == "valid"
            assert quality["poll"]["receipt"]["inserted"] == 1
            assert quality["poll"]["receipt"]["duplicates"] == 3
            assert quality["poll"]["receipt"]["duplicate_fraction"] == 0.75
        changed = await collect_goal_ci_measurements(
            factory, now=datetime.now(UTC), tenant_scope=tenant
        )
        assert changed.recorded == 2 and changed.failed == 0
        async with factory.begin() as session:
            active = await get_goal(session, principal, goal_id, now=datetime.now(UTC))
            assert active["status"]["lifecycle"] == "active"
            assert all(
                m["value"] == 1 and m["sample_count"] == 3 for m in active["health"]["measurements"]
            )
            await session.execute(
                update(SourceConnection)
                .where(SourceConnection.id == source)
                .values(sync_status="failed", last_error_code="fixture_outage")
            )
        async with factory() as session:
            unhealthy = await get_goal(session, principal, goal_id, now=datetime.now(UTC))
            assert not unhealthy["health"]["write_eligible"]
            assert all(m["value"] is None for m in unhealthy["health"]["measurements"])
        degraded = await refresh_active_goals(factory, now=datetime.now(UTC), tenant_scope=tenant)
        assert degraded.degraded == 1
        async with factory.begin() as session:
            await session.execute(
                text("DELETE FROM identity.asset_acl WHERE tenant_id=:t"), {"t": tenant}
            )
        async with factory() as session:
            evidence = await goal_evidence(session, principal, goal_id, now=datetime.now(UTC))
            assert evidence["measurement_evidence"] == []
    finally:
        async with factory.begin() as session:
            for table in (
                "infra.jobs",
                "infra.outbox_events",
                "infra.audit_events",
                "infra.artifact_metadata",
                "world.claim_evidence",
                "world.claims",
                "world.observations",
                "world.source_cursors",
                "world.source_connections",
                "planning.goal_measurements",
                "planning.goal_versions",
                "planning.goals",
                "identity.asset_acl",
                "identity.memberships",
                "identity.assets",
            ):
                await session.execute(
                    text(f"DELETE FROM {table} WHERE tenant_id=:t"), {"t": tenant}
                )
            await session.execute(text("DELETE FROM identity.users WHERE id=:u"), {"u": owner})
            await session.execute(
                text("DELETE FROM identity.organizations WHERE id=:t"), {"t": tenant}
            )
        await engine.dispose()
        for obj in s3.list_objects_v2(Bucket=bucket).get("Contents", []):
            s3.delete_object(Bucket=bucket, Key=obj["Key"])
        s3.delete_bucket(Bucket=bucket)
