import os
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from aeo_api.auth import AccessContext, get_access_context
from aeo_api.main import create_app
from aeo_platform.db import get_session
from aeo_platform.models import (
    Asset,
    Claim,
    ClaimEvidence,
    Observation,
    Organization,
    SourceConnection,
)
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DATABASE_URL = os.getenv("AEO_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    DATABASE_URL is None,
    reason="Set AEO_TEST_DATABASE_URL to run PostgreSQL integration tests",
)


@pytest.mark.asyncio
async def test_world_api_returns_tenant_scoped_assets_and_claim_provenance(monkeypatch) -> None:
    engine = create_async_engine(DATABASE_URL)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    tenant_id = uuid4()
    asset_id = uuid4()
    observation_id = uuid4()
    claim_id = uuid4()
    now = datetime.now(UTC)
    subject_ref = "https://github.com/aeo-test/world-api"

    try:
        async with session_factory() as session:
            async with session.begin():
                session.add(
                    Organization(
                        id=tenant_id,
                        slug=f"world-api-{tenant_id.hex}",
                        name="World API Integration Test",
                    )
                )
                await session.flush()
                session.add(
                    Asset(
                        id=asset_id,
                        tenant_id=tenant_id,
                        asset_type="repository",
                        name="World API Fixture",
                        canonical_ref=subject_ref,
                        metadata_json={"provider": "github"},
                    )
                )
                await session.flush()
                session.add_all(
                    [
                        SourceConnection(
                            id=uuid4(),
                            tenant_id=tenant_id,
                            asset_id=asset_id,
                            provider="github",
                            external_id="aeo-test/world-api",
                            canonical_url=subject_ref,
                            access_mode="read_only",
                            status="active",
                            sync_status="idle",
                            sync_interval_seconds=900,
                            next_sync_at=now,
                        ),
                        Observation(
                            id=observation_id,
                            tenant_id=tenant_id,
                            source_key="github:aeo-test/world-api",
                            source_event_id="repository:snapshot",
                            asset_id=asset_id,
                            event_type="github.repository.snapshot",
                            title="World API Fixture",
                            summary="Repository metadata",
                            external_url=subject_ref,
                            occurred_at=now,
                            observed_at=now,
                            payload_digest=f"sha256:{'a' * 64}",
                        ),
                        Claim(
                            id=claim_id,
                            tenant_id=tenant_id,
                            subject_ref=subject_ref,
                            predicate="repository.default_branch",
                            object_value="main",
                            confidence=1.0,
                            status="active",
                            first_seen_at=now,
                            last_seen_at=now,
                        ),
                    ]
                )
                await session.flush()
                session.add(
                    ClaimEvidence(
                        id=uuid4(),
                        tenant_id=tenant_id,
                        claim_id=claim_id,
                        observation_id=observation_id,
                        evidence_role="supports",
                    )
                )

        application = create_app()
        application.dependency_overrides[get_access_context] = lambda: AccessContext(tenant_id)

        async def override_session():
            async with session_factory() as session:
                yield session

        application.dependency_overrides[get_session] = override_session
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assets_response = await client.get("/v1/world/assets")
            claims_response = await client.get(f"/v1/world/claims?asset_id={asset_id}")

        assert assets_response.status_code == 200
        asset_result = assets_response.json()["assets"][0]
        assert asset_result["id"] == str(asset_id)
        assert asset_result["observation_count"] == 1
        assert asset_result["active_claim_count"] == 1
        assert asset_result["source"]["access_mode"] == "read_only"

        assert claims_response.status_code == 200
        claim_result = claims_response.json()["claims"][0]
        assert claim_result["predicate"] == "repository.default_branch"
        assert claim_result["object_value"] == "main"
        assert claim_result["evidence_count"] == 1
        assert claim_result["evidence"][0]["observation_id"] == str(observation_id)
    finally:
        async with session_factory() as session:
            async with session.begin():
                await session.execute(
                    delete(ClaimEvidence).where(ClaimEvidence.tenant_id == tenant_id)
                )
                await session.execute(delete(Claim).where(Claim.tenant_id == tenant_id))
                await session.execute(delete(Observation).where(Observation.tenant_id == tenant_id))
                await session.execute(
                    delete(SourceConnection).where(SourceConnection.tenant_id == tenant_id)
                )
                await session.execute(delete(Asset).where(Asset.tenant_id == tenant_id))
                await session.execute(delete(Organization).where(Organization.id == tenant_id))
        await engine.dispose()
