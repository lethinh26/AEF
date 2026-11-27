"""Trusted CI ingestion projection and ACL-scoped goal measurement aggregation."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from aeo_contracts.ci_metrics import (
    MAX_POPULATION,
    WINDOWS,
    CIMeasurementEvidence,
    CISnapshot,
    RunEvidence,
    RunPopulation,
    SourcePopulation,
)
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aeo_platform.models import ArtifactMetadata, Observation, SourceConnection, SourceCursor

_TERMINAL = {
    "success",
    "failure",
    "neutral",
    "cancelled",
    "skipped",
    "timed_out",
    "action_required",
    "stale",
    "startup_failure",
}
_RUNNING = {"queued", "in_progress", "waiting", "requested", "pending"}


def _date(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Invalid run timestamp")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.utcoffset() is None:
        raise ValueError("Missing timestamp timezone")
    return parsed.astimezone(UTC)


def build_ci_snapshot(
    rows: list[tuple[dict, dict, str, bytes]],
    *,
    collected_at: datetime,
    workflow_since: datetime | None,
) -> CISnapshot | None:
    """Use exactly the payload bytes and observation IDs being committed.

    Latest attempt per run, then latest update within that attempt. Only
    completed runs created in the window enter the denominator. A malformed
    population is unknown, never a zero-failure success.
    """
    try:
        if collected_at.utcoffset() is None:
            raise ValueError("Missing collection timezone")
        covered_since = (
            workflow_since.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
            if workflow_since is not None
            else None
        )
        latest = {}
        for _artifact, observation, _key, body in rows:
            if observation["event_type"] != "github.workflow_run.observed":
                continue
            data = json.loads(body)
            run_id, attempt = data["id"], data["run_attempt"]
            if type(run_id) is not int or run_id <= 0 or type(attempt) is not int or attempt <= 0:
                raise ValueError("Invalid run identity")
            created, updated = _date(data["created_at"]), _date(data["updated_at"])
            if not created <= updated <= collected_at:
                raise ValueError("Invalid run event order")
            status, conclusion = data["status"], data["conclusion"]
            if status == "completed":
                if conclusion not in _TERMINAL:
                    raise ValueError("Unrecognized terminal conclusion")
            elif status not in _RUNNING:
                raise ValueError("Unrecognized workflow status")
            if data["kind"] != "workflow_run" or observation["classification"] not in {
                "internal",
                "public",
            }:
                raise ValueError("Unsupported workflow evidence")
            if (
                observation["source_event_id"]
                != f"workflow_run:{run_id}:{attempt}:{data['updated_at']}"
            ):
                raise ValueError("Workflow identity mismatch")
            ref = RunEvidence(
                observation_id=observation["id"],
                payload_digest=observation["payload_digest"],
                successful=conclusion == "success",
            )
            if ref.payload_digest != "sha256:" + hashlib.sha256(body).hexdigest():
                raise ValueError("Workflow digest mismatch")
            prior = latest.get(run_id)
            if prior and (
                prior[0] != created
                or (prior[1:3] == (attempt, updated) and prior[3:] != (status, ref))
            ):
                raise ValueError("Contradictory run snapshots")
            if prior is None or (attempt, updated) > prior[1:3]:
                latest[run_id] = (created, attempt, updated, status, ref)
        populations = []
        for window, days in WINDOWS.items():
            start = collected_at - timedelta(days=days)
            if covered_since is not None and start < covered_since:
                continue
            refs = tuple(
                row[4]
                for _, row in sorted(latest.items())
                if start <= row[0] <= collected_at and row[3] == "completed"
            )
            if len(refs) <= MAX_POPULATION:
                populations.append(RunPopulation(window=window, evidence=refs))
        return CISnapshot(
            collected_at=collected_at, covered_since=covered_since, populations=tuple(populations)
        )
    except (ValueError, TypeError, KeyError, OverflowError):
        return None


async def read_ci_measurement(
    session: AsyncSession,
    tenant_id: UUID,
    assets: tuple[str, ...],
    window: str,
    *,
    now: datetime,
    stale_hours: int,
) -> CIMeasurementEvidence | None:
    """Caller has already checked owner/scope ACL; fail closed for partial coverage."""
    if window not in WINDOWS:
        return None
    try:
        asset_ids = tuple(UUID(asset) for asset in assets)
    except ValueError:
        return None
    sources = list(
        await session.scalars(
            select(SourceConnection)
            .where(
                SourceConnection.tenant_id == tenant_id,
                SourceConnection.asset_id.in_(asset_ids),
                SourceConnection.provider == "github",
            )
            .order_by(SourceConnection.id)
        )
    )
    if len(sources) != len(asset_ids) or set(s.asset_id for s in sources) != set(asset_ids):
        return None
    populations = []
    for source in sources:
        if (
            source.status != "active"
            or source.sync_status == "failed"
            or source.last_error_code is not None
            or source.last_sync_completed_at is None
            or not timedelta(0)
            <= now - source.last_sync_completed_at
            < timedelta(hours=stale_hours)
        ):
            return None
        source_key = f"github:{source.external_id}"
        cursor = await session.scalar(
            select(SourceCursor).where(
                SourceCursor.tenant_id == tenant_id,
                SourceCursor.source_key == source_key,
            )
        )
        try:
            snapshot = CISnapshot.model_validate(cursor.cursor["ci_metrics"]) if cursor else None
        except (ValidationError, KeyError, TypeError):
            return None
        if snapshot is None or snapshot.collected_at != source.last_sync_completed_at:
            return None
        population = next((p for p in snapshot.populations if p.window == window), None)
        if population is None:
            return None
        ids = tuple(ref.observation_id for ref in population.evidence)
        if ids:
            # Evidence must still exist, be within the same tenant/asset/source,
            # and have its original artifact metadata and digest.
            rows = (
                await session.execute(
                    select(Observation.id, Observation.payload_digest)
                    .join(
                        ArtifactMetadata,
                        (
                            (ArtifactMetadata.tenant_id == Observation.tenant_id)
                            & (
                                ("artifact://" + ArtifactMetadata.storage_key)
                                == Observation.payload_ref
                            )
                            & (("sha256:" + ArtifactMetadata.sha256) == Observation.payload_digest)
                        ),
                    )
                    .where(
                        Observation.tenant_id == tenant_id,
                        Observation.asset_id == source.asset_id,
                        Observation.source_key == source_key,
                        Observation.id.in_(ids),
                        Observation.event_type == "github.workflow_run.observed",
                        Observation.status == "accepted",
                        Observation.classification.in_(("internal", "public")),
                        ArtifactMetadata.classification.in_(("internal", "public")),
                    )
                )
            ).all()
            if dict(rows) != {
                ref.observation_id: ref.payload_digest for ref in population.evidence
            }:
                return None
        serialized = json.dumps(
            population.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
        ).encode()
        populations.append(
            SourcePopulation(
                source_id=source.id,
                asset_id=source.asset_id,
                collected_at=snapshot.collected_at,
                successful=population.successful,
                total=len(ids),
                population_digest="sha256:" + hashlib.sha256(serialized).hexdigest(),
                observation_ids=ids,
            )
        )
    try:
        return CIMeasurementEvidence(sources=tuple(populations))
    except ValidationError:
        return None
