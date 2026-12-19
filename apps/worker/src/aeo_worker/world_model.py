import json
from datetime import datetime
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from aeo_platform.models import Asset, Claim, ClaimEvidence
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

REPOSITORY_CLAIM_FIELDS = {
    "repository.default_branch": "default_branch",
    "repository.language": "language",
    "repository.private": "private",
    "repository.archived": "archived",
    "repository.fork": "fork",
}


def build_repository_claims(
    tenant_id: UUID,
    subject_ref: str,
    payload: dict[str, Any],
    observed_at: datetime,
) -> list[dict[str, Any]]:
    if payload.get("kind") != "repository":
        return []

    claims = []
    for predicate, field in REPOSITORY_CLAIM_FIELDS.items():
        if field not in payload:
            continue
        value = payload[field]
        canonical_value = json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        claim_id = uuid5(
            NAMESPACE_URL,
            f"aeo:claim:{tenant_id}:{subject_ref}:{predicate}:{canonical_value}",
        )
        claims.append(
            {
                "id": claim_id,
                "tenant_id": tenant_id,
                "subject_ref": subject_ref,
                "predicate": predicate,
                "object_value": value,
                "confidence": 1.0,
                "status": "active",
                "first_seen_at": observed_at,
                "last_seen_at": observed_at,
            }
        )
    return claims


def _github_repository_id(canonical_ref: str, payload: dict[str, Any]) -> int | None:
    full_name = payload.get("full_name")
    repository_id = payload.get("id")
    if not (
        isinstance(full_name, str)
        and isinstance(canonical_ref, str)
        and canonical_ref == f"https://github.com/{full_name}"
        and len(full_name.split("/")) == 2
        and all(part not in {"", ".", ".."} for part in full_name.split("/"))
        and type(repository_id) is int
        and 1 <= repository_id <= 2**63 - 1
    ):
        return None
    return repository_id


async def materialize_repository_observation(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    asset_id: UUID,
    observation_id: UUID,
    payload: dict[str, Any],
    observed_at: datetime,
) -> int:
    if payload.get("kind") != "repository":
        return 0

    asset = await session.scalar(
        select(Asset).where(Asset.id == asset_id, Asset.tenant_id == tenant_id).with_for_update()
    )
    if asset is None:
        raise ValueError("Repository observation references an unknown asset")

    asset_metadata = dict(asset.metadata_json or {})
    asset_metadata.update(
        {
            "provider": "github",
            "external_id": payload.get("full_name") or asset_metadata.get("external_id"),
            "full_name": payload.get("full_name"),
            "default_branch": payload.get("default_branch"),
            "language": payload.get("language"),
            "private": bool(payload.get("private")),
            "archived": bool(payload.get("archived")),
            "fork": bool(payload.get("fork")),
            "pushed_at": payload.get("pushed_at"),
            "last_observed_at": observed_at.isoformat(),
        }
    )
    repository_id = _github_repository_id(asset.canonical_ref, payload)
    if repository_id is None:
        asset_metadata.pop("github_repository_id", None)
    else:
        asset_metadata["github_repository_id"] = repository_id
    asset.metadata_json = asset_metadata

    claims = build_repository_claims(tenant_id, asset.canonical_ref, payload, observed_at)
    if not claims:
        return 0

    current_claims = await session.scalars(
        select(Claim)
        .where(
            Claim.tenant_id == tenant_id,
            Claim.subject_ref == asset.canonical_ref,
            Claim.predicate.in_([claim["predicate"] for claim in claims]),
            Claim.status == "active",
        )
        .with_for_update()
    )
    values_by_predicate = {claim["predicate"]: claim["object_value"] for claim in claims}
    for current in current_claims:
        if current.object_value != values_by_predicate[current.predicate]:
            current.status = "superseded"

    await session.execute(
        insert(Claim)
        .values(claims)
        .on_conflict_do_update(
            index_elements=["id"],
            set_={"last_seen_at": observed_at, "status": "active"},
        )
    )

    evidence_rows = [
        {
            "id": uuid5(
                NAMESPACE_URL,
                f"aeo:claim-evidence:{claim['id']}:{observation_id}:supports",
            ),
            "tenant_id": tenant_id,
            "claim_id": claim["id"],
            "observation_id": observation_id,
            "evidence_role": "supports",
        }
        for claim in claims
    ]
    await session.execute(
        insert(ClaimEvidence)
        .values(evidence_rows)
        .on_conflict_do_nothing(index_elements=["claim_id", "observation_id", "evidence_role"])
    )
    return len(claims)
