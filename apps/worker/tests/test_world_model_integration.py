import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from aeo_platform.models import Asset, Claim, ClaimEvidence, Observation, Organization
from aeo_worker.world_model import materialize_repository_observation
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DATABASE_URL = os.getenv("AEO_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    DATABASE_URL is None,
    reason="Set AEO_TEST_DATABASE_URL to run PostgreSQL integration tests",
)


@pytest.mark.asyncio
async def test_repository_claims_keep_evidence_and_supersede_changed_values() -> None:
    engine = create_async_engine(DATABASE_URL)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    tenant_id = uuid4()
    asset_id = uuid4()
    first_observation_id = uuid4()
    second_observation_id = uuid4()
    subject_ref = "https://github.com/aeo-test/world-model"
    first_seen = datetime.now(UTC)
    second_seen = first_seen + timedelta(minutes=5)
    first_payload = {
        "kind": "repository",
        "full_name": "aeo-test/world-model",
        "default_branch": "main",
        "language": "Python",
        "private": False,
        "archived": False,
        "fork": False,
        "pushed_at": first_seen.isoformat(),
    }
    second_payload = {**first_payload, "default_branch": "develop", "pushed_at": second_seen.isoformat()}

    try:
        async with session_factory() as session:
            async with session.begin():
                session.add(
                    Organization(
                        id=tenant_id,
                        slug=f"world-model-{tenant_id.hex}",
                        name="World Model Integration Test",
                    )
                )
                await session.flush()
                session.add(
                    Asset(
                        id=asset_id,
                        tenant_id=tenant_id,
                        asset_type="repository",
                        name="New-API",
                        canonical_ref=subject_ref,
                        metadata_json={"provider": "github"},
                    )
                )
                session.add(
                    Observation(
                        id=first_observation_id,
                        tenant_id=tenant_id,
                        source_key="github:aeo-test/world-model",
                        source_event_id="repository:first",
                        asset_id=asset_id,
                        event_type="github.repository.snapshot",
                        title="aeo-test/world-model",
                        summary="Repository snapshot",
                        occurred_at=first_seen,
                        observed_at=first_seen,
                    )
                )
                await session.flush()
                assert await materialize_repository_observation(
                    session,
                    tenant_id=tenant_id,
                    asset_id=asset_id,
                    observation_id=first_observation_id,
                    payload=first_payload,
                    observed_at=first_seen,
                ) == 5

        async with session_factory() as session:
            async with session.begin():
                assert await materialize_repository_observation(
                    session,
                    tenant_id=tenant_id,
                    asset_id=asset_id,
                    observation_id=first_observation_id,
                    payload=first_payload,
                    observed_at=first_seen,
                ) == 5
                session.add(
                    Observation(
                        id=second_observation_id,
                        tenant_id=tenant_id,
                        source_key="github:aeo-test/world-model",
                        source_event_id="repository:second",
                        asset_id=asset_id,
                        event_type="github.repository.snapshot",
                        title="aeo-test/world-model",
                        summary="Updated repository snapshot",
                        occurred_at=second_seen,
                        observed_at=second_seen,
                    )
                )
                await session.flush()
                await materialize_repository_observation(
                    session,
                    tenant_id=tenant_id,
                    asset_id=asset_id,
                    observation_id=second_observation_id,
                    payload=second_payload,
                    observed_at=second_seen,
                )

        async with session_factory() as session:
            branch_claims = list(
                await session.scalars(
                    select(Claim).where(
                        Claim.tenant_id == tenant_id,
                        Claim.predicate == "repository.default_branch",
                    )
                )
            )
            assert len(branch_claims) == 2
            assert {claim.status for claim in branch_claims} == {"active", "superseded"}
            active_claim = next(claim for claim in branch_claims if claim.status == "active")
            assert active_claim.object_value == "develop"
            assert await session.scalar(
                select(func.count(ClaimEvidence.id)).where(
                    ClaimEvidence.tenant_id == tenant_id,
                    ClaimEvidence.claim_id == active_claim.id,
                )
            ) == 1
            assert await session.scalar(
                select(func.count(ClaimEvidence.id)).where(ClaimEvidence.tenant_id == tenant_id)
            ) == 10
            asset = await session.get(Asset, asset_id)
            assert asset is not None
            assert asset.name == "New-API"
            assert asset.metadata_json["default_branch"] == "develop"
            assert asset.metadata_json["language"] == "Python"
    finally:
        async with session_factory() as session:
            async with session.begin():
                await session.execute(delete(ClaimEvidence).where(ClaimEvidence.tenant_id == tenant_id))
                await session.execute(delete(Claim).where(Claim.tenant_id == tenant_id))
                await session.execute(delete(Observation).where(Observation.tenant_id == tenant_id))
                await session.execute(delete(Asset).where(Asset.tenant_id == tenant_id))
                await session.execute(delete(Organization).where(Organization.id == tenant_id))
        await engine.dispose()
