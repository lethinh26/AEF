import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import structlog
from aeo_contracts.events import EventEnvelope
from aeo_github import GitHubAPIError, GitHubClient, collect_repository_snapshot
from aeo_github.normalize import parse_timestamp, redact_observation
from aeo_platform.bootstrap import LOCAL_ORGANIZATION_ID
from aeo_platform.ci_metrics import build_ci_snapshot
from aeo_platform.config import get_settings, runtime_redactor
from aeo_platform.db import get_session_factory
from aeo_platform.models import (
    ArtifactMetadata,
    ArtifactUploadReservation,
    AuditEvent,
    Observation,
    OutboxEvent,
    SourceConnection,
    SourceCursor,
)
from aeo_platform.object_store import ArtifactStore
from aeo_platform.outbox import append_event
from aeo_platform.source_jobs import queue_github_opportunity_analysis
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aeo_worker.leases import JobLease, JobLeaseLostError, assert_job_lease
from aeo_worker.world_model import materialize_repository_observation

logger = structlog.get_logger(__name__)
ARTIFACT_UPLOAD_RESERVATION_TTL = timedelta(hours=24)


def _retry_deadline(now: datetime, seconds: int) -> datetime:
    try:
        return now + timedelta(seconds=max(1, seconds))
    except OverflowError:
        return datetime.max.replace(tzinfo=UTC)


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


async def upload_reserved_artifacts(
    store: ArtifactStore,
    payloads_by_key: dict[str, bytes],
    *,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    semaphore = asyncio.Semaphore(8)

    async def upload(storage_key: str, payload_bytes: bytes) -> None:
        digest = storage_key.rsplit("/", maxsplit=1)[-1].removesuffix(".json")
        async with semaphore:
            await store.put_bytes(
                storage_key,
                payload_bytes,
                content_type="application/json",
                sha256=digest,
            )

    async def upload_all() -> None:
        results = await asyncio.gather(
            *(upload(key, body) for key, body in payloads_by_key.items()),
            return_exceptions=True,
        )
        errors = [result for result in results if isinstance(result, BaseException)]
        if errors:
            raise errors[0]

    if not payloads_by_key:
        return

    storage_keys = sorted(payloads_by_key)
    async with session_factory() as session:
        async with session.begin():
            reservations = await session.scalars(
                select(ArtifactUploadReservation)
                .where(ArtifactUploadReservation.storage_key.in_(storage_keys))
                .order_by(ArtifactUploadReservation.storage_key)
                .with_for_update()
            )
            reserved_keys = {reservation.storage_key for reservation in reservations}
            if reserved_keys != set(storage_keys):
                raise RuntimeError("Artifact upload reservation expired before PUT")
            # Keep all reservation locks until every boto3 thread has settled. Cleanup
            # uses SKIP LOCKED, so an expired reservation cannot race an in-flight PUT.
            await _await_completion_despite_cancellation(upload_all())
            renewed_expiry = datetime.now(UTC) + ARTIFACT_UPLOAD_RESERVATION_TTL
            renewal = await session.execute(
                update(ArtifactUploadReservation)
                .where(ArtifactUploadReservation.storage_key.in_(storage_keys))
                .values(expires_at=renewed_expiry)
            )
            if renewal.rowcount != len(storage_keys):
                raise RuntimeError("Artifact upload reservation disappeared before renewal")


async def _mark_source_failed(
    source_id: UUID,
    code: str,
    *,
    terminal: bool = False,
    retry_after_seconds: int | None = None,
    lease: JobLease | None = None,
) -> None:
    now = datetime.now(UTC)
    factory = get_session_factory()
    async with factory() as session:
        async with session.begin():
            await assert_job_lease(session, lease)
            source = await session.scalar(
                select(SourceConnection).where(SourceConnection.id == source_id).with_for_update()
            )
            if source is not None:
                if terminal:
                    source.status = "error"
                source.sync_status = "failed"
                source.last_error_code = code[:120]
                if retry_after_seconds is not None:
                    retry_deadline = _retry_deadline(now, retry_after_seconds)
                    if source.retry_after_at is None or source.retry_after_at < retry_deadline:
                        source.retry_after_at = retry_deadline
                    next_sync_deadline = _retry_deadline(now, max(300, retry_after_seconds))
                    source.next_sync_at = max(
                        _as_utc(source.next_sync_at) or now,
                        next_sync_deadline,
                        _as_utc(source.retry_after_at) or now,
                    )
                else:
                    source.next_sync_at = max(
                        _as_utc(source.next_sync_at) or now,
                        now + timedelta(minutes=5),
                        _as_utc(source.retry_after_at) or now,
                    )


async def _persist_source_retry_deadline(source_id: UUID, retry_after_seconds: int) -> None:
    """Persist a monotonic upstream cooldown even if this worker has lost its lease."""
    now = datetime.now(UTC)
    retry_deadline = _retry_deadline(now, retry_after_seconds)
    factory = get_session_factory()
    async with factory() as session:
        async with session.begin():
            source = await session.scalar(
                select(SourceConnection).where(SourceConnection.id == source_id).with_for_update()
            )
            if source is not None:
                if source.retry_after_at is None or source.retry_after_at < retry_deadline:
                    source.retry_after_at = retry_deadline
                source.next_sync_at = max(
                    _as_utc(source.next_sync_at) or now,
                    retry_deadline,
                    _as_utc(source.retry_after_at) or now,
                )


async def _await_completion_despite_cancellation(
    awaitable,
) -> Any:
    task = asyncio.create_task(awaitable)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                cancelled = True
            else:
                break
        except BaseException:
            # The task is done with an error; defer propagating it until we know
            # whether caller cancellation must take precedence.
            break
    if cancelled:
        try:
            task.result()
        except BaseException:
            # Cancellation remains the caller-visible outcome even if the
            # protected operation also failed while we waited for it to settle.
            pass
        raise asyncio.CancelledError
    return task.result()


async def handle_github_sync(payload: dict[str, Any], lease: JobLease | None = None) -> None:
    settings = get_settings()
    token = settings.github_token_value
    source_id = UUID(payload["source_connection_id"])
    factory = get_session_factory()

    async with factory() as session:
        async with session.begin():
            await assert_job_lease(session, lease)
            source = await session.scalar(
                select(SourceConnection).where(SourceConnection.id == source_id).with_for_update()
            )
            if source is None:
                raise ValueError("GitHub source connection does not exist")
            if source.tenant_id != LOCAL_ORGANIZATION_ID:
                raise ValueError("Global observer credentials cannot access another tenant")
            if (
                source.provider != "github"
                or source.external_id not in settings.github_repositories
            ):
                raise ValueError("GitHub source is outside the configured observer scope")
            if source.status != "active":
                source.sync_status = "idle"
                return
            source.sync_status = "running"
            sync_started_at = datetime.now(UTC)
            source.last_sync_started_at = sync_started_at
            source.last_error_code = None
            tenant_id = source.tenant_id
            asset_id = source.asset_id
            repository_slug = source.external_id
            source_key = f"github:{repository_slug}"
            previous_sync = source.last_sync_completed_at
            cursor_row = await session.scalar(
                select(SourceCursor).where(
                    SourceCursor.tenant_id == tenant_id,
                    SourceCursor.source_key == source_key,
                )
            )
            cursor_data = cursor_row.cursor if cursor_row is not None else {}
            stored_watermarks = (
                cursor_data.get("resource_watermarks", {}) if isinstance(cursor_data, dict) else {}
            )
            if not isinstance(stored_watermarks, dict):
                stored_watermarks = {}
            resource_watermarks: dict[str, datetime] = {}
            for resource in ("commits", "pull_requests", "issues", "workflow_runs"):
                stored_watermark = stored_watermarks.get(resource)
                watermark = parse_timestamp(
                    stored_watermark if isinstance(stored_watermark, str) else None
                )
                if watermark is None:
                    watermark = previous_sync
                if watermark is not None:
                    overlap = (
                        timedelta(days=30) if resource == "workflow_runs" else timedelta(days=2)
                    )
                    resource_watermarks[resource] = watermark - overlap

    if not token and repository_slug not in settings.github_public_repositories:
        await _mark_source_failed(source_id, "github_token_missing", lease=lease)
        raise RuntimeError("A GitHub read-only credential is required for this private source")

    client = GitHubClient(token)
    try:
        records = await collect_repository_snapshot(
            client,
            repository_slug,
            resource_watermarks=resource_watermarks,
        )
    except GitHubAPIError as error:
        if error.retry_after_seconds is not None:
            try:
                await _await_completion_despite_cancellation(
                    _persist_source_retry_deadline(source_id, error.retry_after_seconds)
                )
            except asyncio.CancelledError:
                raise
            except Exception as persistence_error:
                logger.warning(
                    "github_retry_deadline_persistence_failed",
                    repository=repository_slug,
                    error_type=type(persistence_error).__name__,
                )
        try:
            await _mark_source_failed(
                source_id,
                error.code,
                terminal=not error.retryable,
                retry_after_seconds=error.retry_after_seconds,
                lease=lease,
            )
        except JobLeaseLostError:
            if error.retry_after_seconds is not None:
                try:
                    await _await_completion_despite_cancellation(
                        _persist_source_retry_deadline(source_id, error.retry_after_seconds)
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as persistence_error:
                    logger.warning(
                        "github_retry_deadline_persistence_failed_after_lease_loss",
                        repository=repository_slug,
                        error_type=type(persistence_error).__name__,
                    )
            raise
        except Exception as persistence_error:
            logger.warning(
                "github_source_failure_persistence_failed",
                repository=repository_slug,
                error_type=type(persistence_error).__name__,
            )
            # Preserve Retry-After on the exception so finish_job can make a final
            # lease-guarded attempt to persist the source deadline and clamp the job.
            raise error from persistence_error
        logger.warning(
            "github_source_sync_rejected",
            repository=repository_slug,
            error_code=error.code,
            status_code=error.status_code,
            retry_after_seconds=error.retry_after_seconds,
        )
        raise
    except Exception as error:
        await _mark_source_failed(source_id, "github_sync_failed", lease=lease)
        logger.warning(
            "github_source_sync_failed",
            repository=repository_slug,
            error_type=type(error).__name__,
        )
        raise
    finally:
        await client.aclose()

    observed_at = datetime.now(UTC)
    store = ArtifactStore()
    observation_rows: list[dict[str, Any]] = []
    claim_count = 0

    async def prepare_record(
        record,
    ) -> tuple[dict[str, Any], dict[str, Any], str, bytes]:
        payload_bytes = json.dumps(
            record.payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        digest = hashlib.sha256(payload_bytes).hexdigest()
        owner, repository = repository_slug.split("/", maxsplit=1)
        storage_key = f"github/{owner}/{repository}/observations/{digest[:2]}/{digest}.json"
        observation_id = uuid5(
            NAMESPACE_URL,
            f"aeo:observation:{tenant_id}:{source_key}:{record.source_event_id}",
        )
        artifact_id = uuid5(NAMESPACE_URL, f"aeo:artifact:{tenant_id}:{storage_key}")
        artifact = {
            "id": artifact_id,
            "tenant_id": tenant_id,
            "storage_key": storage_key,
            "media_type": "application/json",
            "size_bytes": len(payload_bytes),
            "sha256": digest,
            "classification": record.classification,
        }
        observation = {
            "id": observation_id,
            "tenant_id": tenant_id,
            "source_key": source_key,
            "source_event_id": record.source_event_id,
            "asset_id": asset_id,
            "event_type": record.event_type,
            "title": record.title,
            "summary": record.summary,
            "external_url": record.external_url,
            "occurred_at": record.occurred_at,
            "observed_at": observed_at,
            "payload_ref": f"artifact://{storage_key}",
            "payload_digest": f"sha256:{digest}",
            "classification": record.classification,
            "status": "accepted",
        }
        return artifact, observation, storage_key, payload_bytes

    try:
        redactor = runtime_redactor(settings)
        records = [redact_observation(record, redactor) for record in records]
        prepared = await asyncio.gather(*(prepare_record(record) for record in records))
        ci_snapshot = build_ci_snapshot(
            prepared,
            collected_at=observed_at,
            workflow_since=resource_watermarks.get("workflow_runs"),
        )
        observation_rows = [item[1] for item in prepared]
        payloads_by_key = {item[2]: item[3] for item in prepared}
        storage_keys = set(payloads_by_key)

        if storage_keys:
            reservation_expiry = datetime.now(UTC) + ARTIFACT_UPLOAD_RESERVATION_TTL
            reservation_rows = [
                {"storage_key": storage_key, "expires_at": reservation_expiry}
                for storage_key in sorted(storage_keys)
            ]
            async with factory() as session:
                async with session.begin():
                    await assert_job_lease(session, lease)
                    reservation_insert = insert(ArtifactUploadReservation).values(reservation_rows)
                    await session.execute(
                        reservation_insert.on_conflict_do_update(
                            index_elements=[ArtifactUploadReservation.storage_key],
                            set_={
                                "expires_at": func.greatest(
                                    ArtifactUploadReservation.expires_at,
                                    reservation_insert.excluded.expires_at,
                                )
                            },
                        )
                    )

        await upload_reserved_artifacts(
            store,
            payloads_by_key,
            session_factory=factory,
        )

        async with factory() as session:
            async with session.begin():
                await assert_job_lease(session, lease)
                if storage_keys:
                    reservations = await session.scalars(
                        select(ArtifactUploadReservation)
                        .where(ArtifactUploadReservation.storage_key.in_(storage_keys))
                        .order_by(ArtifactUploadReservation.storage_key)
                        .with_for_update()
                    )
                    reserved_keys = {reservation.storage_key for reservation in reservations}
                    missing_keys = storage_keys - reserved_keys
                    if missing_keys:
                        missing_uris = {f"artifact://{key}" for key in missing_keys}
                        existing_metadata = set(
                            await session.scalars(
                                select(ArtifactMetadata.storage_key).where(
                                    ArtifactMetadata.storage_key.in_(missing_keys)
                                )
                            )
                        )
                        existing_observation_refs = set(
                            await session.scalars(
                                select(Observation.payload_ref).where(
                                    Observation.payload_ref.in_(missing_uris)
                                )
                            )
                        )
                        existing_outbox_refs = set(
                            await session.scalars(
                                select(OutboxEvent.payload_ref).where(
                                    OutboxEvent.payload_ref.in_(missing_uris)
                                )
                            )
                        )
                        already_referenced = existing_metadata | {
                            uri.removeprefix("artifact://")
                            for uri in existing_observation_refs | existing_outbox_refs
                            if isinstance(uri, str) and uri.startswith("artifact://")
                        }
                        if missing_keys - already_referenced:
                            raise RuntimeError(
                                "Artifact upload reservation expired before persistence"
                            )

                inserted_ids: set[UUID] = set()
                if observation_rows:
                    result = await session.execute(
                        insert(Observation)
                        .values(observation_rows)
                        .on_conflict_do_nothing(
                            index_elements=["tenant_id", "source_key", "source_event_id"]
                        )
                        .returning(Observation.id)
                    )
                    inserted_ids = set(result.scalars().all())
                inserted_count = len(inserted_ids)
                duplicate_count = len(observation_rows) - inserted_count

                referenced_artifacts = {
                    artifact["storage_key"]: artifact
                    for artifact, observation, _storage_key, _payload_bytes in prepared
                    if observation["id"] in inserted_ids
                }
                if referenced_artifacts:
                    await session.execute(
                        insert(ArtifactMetadata)
                        .values([referenced_artifacts[key] for key in sorted(referenced_artifacts)])
                        .on_conflict_do_nothing(index_elements=["tenant_id", "storage_key"])
                    )

                if storage_keys:
                    artifact_uris = {f"artifact://{key}" for key in storage_keys}
                    metadata_keys = set(
                        await session.scalars(
                            select(ArtifactMetadata.storage_key).where(
                                ArtifactMetadata.storage_key.in_(storage_keys)
                            )
                        )
                    )
                    observation_uris = set(
                        await session.scalars(
                            select(Observation.payload_ref).where(
                                Observation.payload_ref.in_(artifact_uris)
                            )
                        )
                    )
                    outbox_uris = set(
                        await session.scalars(
                            select(OutboxEvent.payload_ref).where(
                                OutboxEvent.payload_ref.in_(artifact_uris)
                            )
                        )
                    )
                    referenced_keys = metadata_keys | {
                        uri.removeprefix("artifact://")
                        for uri in observation_uris | outbox_uris
                        if isinstance(uri, str) and uri.startswith("artifact://")
                    }
                    unreferenced_keys = storage_keys - referenced_keys
                    if referenced_keys:
                        await session.execute(
                            delete(ArtifactUploadReservation).where(
                                ArtifactUploadReservation.storage_key.in_(referenced_keys)
                            )
                        )
                    if unreferenced_keys:
                        await session.execute(
                            update(ArtifactUploadReservation)
                            .where(ArtifactUploadReservation.storage_key.in_(unreferenced_keys))
                            .values(expires_at=datetime.now(UTC) + ARTIFACT_UPLOAD_RESERVATION_TTL)
                        )

                repository_record = next(
                    (
                        record
                        for record in records
                        if record.event_type == "github.repository.snapshot"
                    ),
                    None,
                )
                if repository_record is not None:
                    repository_observation_id = uuid5(
                        NAMESPACE_URL,
                        f"aeo:observation:{tenant_id}:{source_key}:{repository_record.source_event_id}",
                    )
                    claim_count = await materialize_repository_observation(
                        session,
                        tenant_id=tenant_id,
                        asset_id=asset_id,
                        observation_id=repository_observation_id,
                        payload=repository_record.payload,
                        observed_at=observed_at,
                    )

                cursor = await session.scalar(
                    select(SourceCursor).where(
                        SourceCursor.tenant_id == tenant_id,
                        SourceCursor.source_key == source_key,
                    )
                )
                cursor_data = {
                    "schema_version": 2,
                    "last_synced_at": observed_at.isoformat(),
                    "resource_watermarks": {
                        resource: observed_at.isoformat()
                        for resource in ("commits", "pull_requests", "issues", "workflow_runs")
                    },
                    "collection_counts": {
                        "commits": sum(
                            record.event_type == "github.commit.observed" for record in records
                        ),
                        "pull_requests": sum(
                            record.event_type == "github.pull_request.observed"
                            for record in records
                        ),
                        "issues": sum(
                            record.event_type == "github.issue.observed" for record in records
                        ),
                        "workflow_runs": sum(
                            record.event_type == "github.workflow_run.observed"
                            for record in records
                        ),
                    },
                    "last_snapshot_count": len(records),
                    "last_inserted_count": inserted_count,
                    "last_duplicate_count": duplicate_count,
                    "ci_metrics": ci_snapshot.model_dump(mode="json") if ci_snapshot else None,
                }
                if cursor is None:
                    session.add(
                        SourceCursor(
                            id=uuid5(NAMESPACE_URL, f"aeo:cursor:{tenant_id}:{source_key}"),
                            tenant_id=tenant_id,
                            source_key=source_key,
                            cursor=cursor_data,
                        )
                    )
                else:
                    cursor.cursor = cursor_data
                    cursor.updated_at = observed_at

                source = await session.scalar(
                    select(SourceConnection)
                    .where(SourceConnection.id == source_id)
                    .with_for_update()
                )
                if source is not None:
                    source.sync_status = "idle"
                    source.last_sync_completed_at = observed_at
                    source.last_observation_at = (
                        observed_at if records else source.last_observation_at
                    )
                    source.next_sync_at = observed_at + timedelta(
                        seconds=source.sync_interval_seconds
                    )
                    # A stale worker may persist a rate-limit response observed
                    # after this sync began. Do not let this older in-flight sync
                    # clear a cooldown learned while it was already running.
                    if source.retry_after_at is None or source.retry_after_at <= sync_started_at:
                        source.retry_after_at = None
                    source.last_error_code = None

                session.add(
                    AuditEvent(
                        id=uuid4(),
                        tenant_id=tenant_id,
                        actor="service:github-observer",
                        action="source.sync.completed",
                        resource_type="source_connection",
                        resource_id=str(source_id),
                        outcome="success",
                        correlation_id=uuid4(),
                        details={
                            "provider": "github",
                            "repository": repository_slug,
                            "fetched": len(records),
                            "inserted": inserted_count,
                            "duplicates": duplicate_count,
                            "claims_materialized": claim_count,
                        },
                    )
                )
                await append_event(
                    session,
                    EventEnvelope(
                        event_id=uuid5(
                            NAMESPACE_URL,
                            f"aeo:event:source-sync:{source_id}:{observed_at.isoformat()}",
                        ),
                        event_type="observation.received",
                        event_version=1,
                        aggregate_type="source_sync",
                        aggregate_id=uuid5(
                            NAMESPACE_URL, f"aeo:source-sync:{source_id}:{observed_at.isoformat()}"
                        ),
                        aggregate_version=1,
                        tenant_id=tenant_id,
                        occurred_at=observed_at,
                        observed_at=observed_at,
                        actor="service:github-observer",
                        correlation_id=source_id,
                        payload={
                            "repository": repository_slug,
                            "fetched": len(records),
                            "inserted": inserted_count,
                            "duplicates": duplicate_count,
                            "claims_materialized": claim_count,
                        },
                    ),
                )
                await queue_github_opportunity_analysis(session, source_id)
    except JobLeaseLostError:
        raise
    except Exception as error:
        await _mark_source_failed(source_id, "artifact_persistence_failed", lease=lease)
        logger.warning(
            "github_source_persistence_failed",
            repository=repository_slug,
            error_type=type(error).__name__,
        )
        raise

    logger.info(
        "github_source_sync_completed",
        repository=repository_slug,
        fetched=len(records),
        inserted=inserted_count,
        duplicates=duplicate_count,
        claims_materialized=claim_count,
    )
