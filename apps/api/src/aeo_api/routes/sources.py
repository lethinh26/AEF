import hashlib
import hmac
import json
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID

from aeo_contracts.redaction import safe_github_evidence_url
from aeo_platform.bootstrap import LOCAL_ORGANIZATION_ID, ensure_configured_github_sources
from aeo_platform.config import get_settings, runtime_redactor
from aeo_platform.db import get_session
from aeo_platform.idempotency import (
    IdempotencyConflict,
    claim_idempotency_key,
    complete_idempotency,
    request_hash,
)
from aeo_platform.models import Asset, Observation, SourceConnection, SourceCursor
from aeo_platform.object_store import ArtifactStore
from aeo_platform.source_jobs import queue_due_github_syncs
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from sqlalchemy import func, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from aeo_api.auth import LOCAL_ACCESS, Access, require_local_observer
from aeo_api.source_quality import LAG_SAMPLE_LIMIT, lag_quality, poll_quality, source_freshness

router = APIRouter(prefix="/v1", tags=["sources", "evidence"])


def _has_unknown_retry_deadline(source: SourceConnection) -> bool:
    retry_after_at = source.retry_after_at
    if (
        source.last_error_code == "github_rate_limited"
        and source.status == "error"
        and retry_after_at is None
    ):
        return True
    if source.last_error_code != "worker_lease_expired" or retry_after_at is None:
        return False
    if retry_after_at.tzinfo is None:
        retry_after_at = retry_after_at.replace(tzinfo=UTC)
    return retry_after_at == datetime.max.replace(tzinfo=UTC)


@router.get("/sources")
async def list_sources(
    session: Annotated[AsyncSession, Depends(get_session)],
    access: Access = LOCAL_ACCESS,
) -> dict[str, Any]:
    if access.local:
        async with session.begin():
            await ensure_configured_github_sources(session)

    rows = await session.execute(
        select(SourceConnection, Asset)
        .join(
            Asset,
            (Asset.tenant_id == SourceConnection.tenant_id)
            & (Asset.id == SourceConnection.asset_id),
        )
        .where(
            SourceConnection.tenant_id == access.tenant_id,
            access.asset_scope(SourceConnection.asset_id),
            SourceConnection.provider == "github",
        )
        .order_by(SourceConnection.external_id)
    )
    sources = []
    settings = get_settings()
    for connection, asset in rows:
        sources.append(
            {
                "id": str(connection.id),
                "provider": connection.provider,
                "repository": connection.external_id,
                "name": asset.name,
                "display_name": asset.name,
                "url": connection.canonical_url,
                "access_mode": connection.access_mode,
                "status": connection.status,
                "sync_status": connection.sync_status,
                "sync_interval_seconds": connection.sync_interval_seconds,
                "last_sync_started_at": connection.last_sync_started_at,
                "last_sync_completed_at": connection.last_sync_completed_at,
                "last_observation_at": connection.last_observation_at,
                "next_sync_at": connection.next_sync_at,
                "retry_after_at": connection.retry_after_at,
                "last_error_code": connection.last_error_code,
                "credential_required": (
                    access.local
                    and not bool(settings.github_token_value)
                    and connection.external_id not in settings.github_public_repositories
                ),
            }
        )

    return {
        "repositories": sources,
        "github_credential_configured": access.local and bool(settings.github_token_value),
        "github_public_repositories": settings.github_public_repositories if access.local else [],
        "sync_available": access.local
        and bool(settings.github_token_value or settings.github_public_repositories),
        "local_observer": access.local,
        "sync_interval_seconds": settings.github_sync_interval_seconds,
        "mode": "read_only",
    }


@router.get("/sources/{source_id}/quality")
async def get_source_quality(
    source_id: UUID,
    session: Annotated[AsyncSession, Depends(get_session)],
    response: Response,
    access: Access = LOCAL_ACCESS,
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    # One statement gives cursor, connection, database time and a bounded
    # observation sample the same statement snapshot and authorization scope.
    key = SourceConnection.provider + ":" + SourceConnection.external_id
    recent = (
        select(Observation.occurred_at, Observation.observed_at, Observation.id)
        .where(
            Observation.tenant_id == SourceConnection.tenant_id,
            Observation.asset_id == SourceConnection.asset_id,
            Observation.source_key == key,
            Observation.status == "accepted",
            access.observation_scope(),
        )
        .order_by(Observation.observed_at.desc(), Observation.id)
        .limit(LAG_SAMPLE_LIMIT + 1)
        .correlate(SourceConnection)
        .lateral("recent")
    )
    rows = (
        await session.execute(
            select(
                SourceConnection,
                SourceCursor.cursor,
                func.statement_timestamp(),
                recent.c.occurred_at,
                recent.c.observed_at,
            )
            .select_from(SourceConnection)
            .outerjoin(
                SourceCursor,
                (SourceCursor.tenant_id == SourceConnection.tenant_id)
                & (SourceCursor.source_key == key),
            )
            .outerjoin(recent, true())
            .where(
                SourceConnection.id == source_id,
                SourceConnection.tenant_id == access.tenant_id,
                SourceConnection.provider == "github",
                access.asset_scope(SourceConnection.asset_id),
            )
            .order_by(recent.c.observed_at.desc().nulls_last(), recent.c.id)
        )
    ).all()
    if not rows:
        raise HTTPException(404, "Source not found", headers={"Cache-Control": "no-store"})
    source, cursor, now, _, _ = rows[0]
    poll = poll_quality(cursor, source.last_sync_completed_at, now)
    timestamps = [(row[3], row[4]) for row in rows if row[4] is not None]
    return {
        "source_id": str(source.id),
        "repository": source.external_id,
        "as_of": now,
        "sync_status": source.sync_status,
        "freshness": source_freshness(source, now, poll["status"] == "valid"),
        "poll": poll,
        "lag": lag_quality(timestamps, now),
        "completeness_verified": False,
    }


@router.post("/sources/github/sync", status_code=status.HTTP_202_ACCEPTED)
async def sync_github_sources(
    session: Annotated[AsyncSession, Depends(get_session)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    access: Access = LOCAL_ACCESS,
) -> dict[str, Any]:
    require_local_observer(access)
    if not idempotency_key:
        raise HTTPException(status_code=400, detail="Idempotency-Key header is required")
    settings = get_settings()
    async with session.begin():
        try:
            record, previous_response = await claim_idempotency_key(
                session,
                tenant_id=LOCAL_ORGANIZATION_ID,
                key=idempotency_key,
                request_digest=request_hash("sources.github.sync"),
            )
        except (ValueError, IdempotencyConflict) as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        if previous_response is not None:
            return previous_response
        connections = await ensure_configured_github_sources(session)
        allowed_repositories = (
            settings.github_repositories
            if settings.github_token_value
            else settings.github_public_repositories
        )
        for source in connections:
            if (
                source.external_id in allowed_repositories
                and getattr(source, "status", None) == "error"
            ):
                if _has_unknown_retry_deadline(source):
                    # Explicit operator Sync acknowledges an unknown upstream
                    # cooldown after a worker died before persisting its deadline.
                    source.retry_after_at = None
                source.status = "active"
                source.sync_status = "failed"
                source.next_sync_at = datetime.now(UTC)
                source.last_error_code = None
        queued = await queue_due_github_syncs(
            session,
            force=True,
            allowed_repositories=allowed_repositories,
            tenant_id=LOCAL_ORGANIZATION_ID,
        )
        requires_credential = [
            source.external_id
            for source in connections
            if not settings.github_token_value
            and source.external_id not in settings.github_public_repositories
        ]
        response = {
            "queued": len(queued),
            "source_ids": [str(source_id) for source_id in queued],
            "requires_credential": requires_credential,
        }
        complete_idempotency(
            record, response_status=status.HTTP_202_ACCEPTED, response_body=response
        )
    return response


@router.get("/observations")
async def list_observations(
    session: Annotated[AsyncSession, Depends(get_session)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    source_id: UUID | None = None,
    access: Access = LOCAL_ACCESS,
) -> dict[str, Any]:
    statement = (
        select(Observation, Asset)
        .outerjoin(
            Asset,
            (Asset.tenant_id == Observation.tenant_id) & (Asset.id == Observation.asset_id),
        )
        .where(Observation.tenant_id == access.tenant_id, access.observation_scope())
        .order_by(Observation.observed_at.desc())
        .limit(limit)
    )
    if source_id is not None:
        connection = await session.scalar(
            select(SourceConnection).where(
                SourceConnection.id == source_id,
                SourceConnection.tenant_id == access.tenant_id,
                access.asset_scope(SourceConnection.asset_id),
            )
        )
        if connection is None:
            raise HTTPException(status_code=404, detail="Source not found")
        statement = statement.where(
            Observation.asset_id == connection.asset_id,
            Observation.source_key == f"{connection.provider}:{connection.external_id}",
        )

    rows = await session.execute(statement)
    observations = []
    redactor = runtime_redactor()
    for observation, asset in rows:
        observations.append(
            {
                "id": str(observation.id),
                "source": asset.name if asset else observation.source_key,
                "source_key": observation.source_key,
                "event_type": observation.event_type,
                "title": redactor.text(observation.title or observation.event_type),
                "summary": redactor.text(observation.summary or ""),
                "external_url": safe_github_evidence_url(observation.external_url, redactor),
                "occurred_at": observation.occurred_at,
                "observed_at": observation.observed_at,
                "payload_ref": observation.payload_ref,
                "payload_digest": observation.payload_digest,
                "classification": observation.classification,
                "status": observation.status,
            }
        )
    return {"observations": observations, "count": len(observations)}


@router.get("/observations/{observation_id}")
async def get_observation(
    observation_id: UUID,
    session: Annotated[AsyncSession, Depends(get_session)],
    access: Access = LOCAL_ACCESS,
) -> dict[str, Any]:
    observation = await session.scalar(
        select(Observation).where(
            Observation.id == observation_id,
            Observation.tenant_id == access.tenant_id,
            access.observation_scope(),
        )
    )
    if observation is None:
        raise HTTPException(status_code=404, detail="Observation not found")
    if not observation.payload_ref or not observation.payload_ref.startswith("artifact://"):
        raise HTTPException(status_code=404, detail="Observation payload is unavailable")

    storage_key = observation.payload_ref.removeprefix("artifact://")
    try:
        payload_bytes = await ArtifactStore().get_bytes(storage_key)
    except Exception as error:
        raise HTTPException(
            status_code=503, detail="Observation payload store is temporarily unavailable"
        ) from error
    expected_digest = (observation.payload_digest or "").removeprefix("sha256:")
    actual_digest = hashlib.sha256(payload_bytes).hexdigest()
    if not expected_digest or not hmac.compare_digest(actual_digest, expected_digest):
        raise HTTPException(
            status_code=503, detail="Observation artifact failed integrity verification"
        )
    try:
        payload = json.loads(payload_bytes)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise HTTPException(
            status_code=503, detail="Observation artifact is not valid JSON"
        ) from error
    redactor = runtime_redactor()
    try:
        safe_payload = redactor.document(payload)
        if isinstance(safe_payload, dict) and "html_url" in safe_payload:
            safe_payload["html_url"] = safe_github_evidence_url(payload.get("html_url"), redactor)
    except ValueError as error:
        raise HTTPException(
            status_code=503, detail="Observation payload cannot be safely displayed"
        ) from error
    return {
        "id": str(observation.id),
        "source_key": observation.source_key,
        "event_type": observation.event_type,
        "title": redactor.text(observation.title or ""),
        "summary": redactor.text(observation.summary or ""),
        "external_url": safe_github_evidence_url(observation.external_url, redactor),
        "occurred_at": observation.occurred_at,
        "observed_at": observation.observed_at,
        "payload_digest": observation.payload_digest,
        "classification": observation.classification,
        "payload": safe_payload,
        "payload_redacted": safe_payload != payload,
    }
