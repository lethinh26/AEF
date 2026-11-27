from typing import Annotated, Any
from uuid import UUID

from aeo_platform.db import get_session
from aeo_platform.models import Asset, Claim, ClaimEvidence, Observation, SourceConnection
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from aeo_api.auth import LOCAL_ACCESS, Access

router = APIRouter(prefix="/v1/world", tags=["world-model"])


@router.get("/assets")
async def list_world_assets(
    session: Annotated[AsyncSession, Depends(get_session)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    access: Access = LOCAL_ACCESS,
) -> dict[str, Any]:
    assets = await session.scalars(
        select(Asset)
        .where(Asset.tenant_id == access.tenant_id, access.asset_scope(Asset.id))
        .order_by(Asset.name)
        .limit(limit)
    )
    results = []
    for asset in assets:
        source = await session.scalar(
            select(SourceConnection).where(
                SourceConnection.tenant_id == access.tenant_id,
                SourceConnection.asset_id == asset.id,
            )
        )
        observation_count = await session.scalar(
            select(func.count(Observation.id)).where(
                Observation.tenant_id == access.tenant_id,
                access.observation_scope(),
                Observation.asset_id == asset.id,
            )
        )
        claim_count = await session.scalar(
            select(func.count(Claim.id)).where(
                Claim.tenant_id == access.tenant_id,
                access.claim_scope(),
                Claim.subject_ref == asset.canonical_ref,
                Claim.status == "active",
            )
        )
        results.append(
            {
                "id": str(asset.id),
                "asset_type": asset.asset_type,
                "name": asset.name,
                "canonical_ref": asset.canonical_ref,
                "status": asset.status,
                "metadata": asset.metadata_json,
                "observation_count": observation_count or 0,
                "active_claim_count": claim_count or 0,
                "source": (
                    {
                        "provider": source.provider,
                        "external_id": source.external_id,
                        "access_mode": source.access_mode,
                        "status": source.status,
                        "sync_status": source.sync_status,
                        "last_sync_completed_at": source.last_sync_completed_at,
                        "last_error_code": source.last_error_code,
                    }
                    if source
                    else None
                ),
            }
        )
    return {"assets": results, "count": len(results)}


@router.get("/claims")
async def list_world_claims(
    session: Annotated[AsyncSession, Depends(get_session)],
    asset_id: UUID | None = None,
    include_superseded: bool = False,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    access: Access = LOCAL_ACCESS,
) -> dict[str, Any]:
    if asset_id is not None:
        asset = await session.scalar(
            select(Asset).where(
                Asset.id == asset_id,
                Asset.tenant_id == access.tenant_id,
                access.asset_scope(Asset.id),
            )
        )
        if asset is None:
            raise HTTPException(status_code=404, detail="Asset not found")

    statement = (
        select(Claim, Asset)
        .join(
            Asset,
            (Asset.tenant_id == Claim.tenant_id) & (Asset.canonical_ref == Claim.subject_ref),
        )
        .where(Claim.tenant_id == access.tenant_id, access.asset_scope(Asset.id), access.claim_scope())
        .order_by(Claim.last_seen_at.desc(), Claim.predicate)
        .limit(limit)
    )
    if asset_id is not None:
        statement = statement.where(Asset.id == asset_id)
    if not include_superseded:
        statement = statement.where(Claim.status == "active")

    rows = await session.execute(statement)
    claims = list(rows)
    claim_ids = [claim.id for claim, _asset in claims]
    evidence_by_claim: dict[UUID, dict[str, Any]] = {
        claim_id: {"count": 0, "items": []} for claim_id in claim_ids
    }
    if claim_ids:
        evidence_rows = await session.execute(
            select(ClaimEvidence, Observation)
            .join(
                Observation,
                (Observation.tenant_id == ClaimEvidence.tenant_id)
                & (Observation.id == ClaimEvidence.observation_id),
            )
            .where(
                ClaimEvidence.tenant_id == access.tenant_id,
                access.observation_scope(),
                ClaimEvidence.claim_id.in_(claim_ids),
            )
            .order_by(ClaimEvidence.created_at.desc())
        )
        for evidence, observation in evidence_rows:
            evidence_data = evidence_by_claim[evidence.claim_id]
            evidence_data["count"] += 1
            if len(evidence_data["items"]) < 10:
                evidence_data["items"].append(
                    {
                        "observation_id": str(observation.id),
                        "event_type": observation.event_type,
                        "title": observation.title or observation.event_type,
                        "external_url": observation.external_url,
                        "occurred_at": observation.occurred_at,
                        "observed_at": observation.observed_at,
                        "payload_digest": observation.payload_digest,
                        "evidence_role": evidence.evidence_role,
                    }
                )

    results = []
    for claim, asset in claims:
        evidence_data = evidence_by_claim[claim.id]
        results.append(
            {
                "id": str(claim.id),
                "asset_id": str(asset.id),
                "asset_name": asset.name,
                "subject_ref": claim.subject_ref,
                "predicate": claim.predicate,
                "object_value": claim.object_value,
                "confidence": float(claim.confidence),
                "status": claim.status,
                "first_seen_at": claim.first_seen_at,
                "last_seen_at": claim.last_seen_at,
                "evidence_count": evidence_data["count"],
                "evidence": evidence_data["items"],
            }
        )
    return {"claims": results, "count": len(results)}
