from datetime import UTC, datetime

import structlog
from aeo_platform.models import (
    ArtifactMetadata,
    ArtifactUploadReservation,
    Observation,
    OutboxEvent,
)
from aeo_platform.object_store import ArtifactStore
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

logger = structlog.get_logger(__name__)


async def collect_expired_artifact_uploads(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    store: ArtifactStore | None = None,
    now: datetime | None = None,
    limit: int = 50,
) -> tuple[int, int]:
    """Delete expired unreferenced objects while holding their reservation row locks.

    Artifact keys are shared across tenants, so every metadata and payload reference is
    checked without tenant filtering. New upload reservations and final observation
    commits serialize on the same reservation row, preventing a concurrent reference
    from appearing between the reference check and object deletion.
    """
    if limit < 1:
        raise ValueError("limit must be positive")

    artifact_store = store or ArtifactStore()
    cutoff = now or datetime.now(UTC)
    deleted = 0
    retained = 0

    async with session_factory() as session:
        async with session.begin():
            reservations = await session.scalars(
                select(ArtifactUploadReservation)
                .where(ArtifactUploadReservation.expires_at <= cutoff)
                .order_by(
                    ArtifactUploadReservation.expires_at,
                    ArtifactUploadReservation.storage_key,
                )
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
            for reservation in reservations:
                storage_key = reservation.storage_key
                artifact_uri = f"artifact://{storage_key}"
                has_metadata = await session.scalar(
                    select(ArtifactMetadata.storage_key)
                    .where(ArtifactMetadata.storage_key == storage_key)
                    .limit(1)
                )
                has_observation_reference = await session.scalar(
                    select(Observation.id)
                    .where(Observation.payload_ref == artifact_uri)
                    .limit(1)
                )
                has_outbox_reference = await session.scalar(
                    select(OutboxEvent.id)
                    .where(OutboxEvent.payload_ref == artifact_uri)
                    .limit(1)
                )

                if has_metadata is None and has_observation_reference is None and has_outbox_reference is None:
                    await artifact_store.delete_object(storage_key)
                    deleted += 1
                else:
                    retained += 1
                await session.delete(reservation)

    if deleted or retained:
        logger.info(
            "artifact_upload_reservations_collected",
            deleted_objects=deleted,
            retained_referenced_objects=retained,
        )
    return deleted, retained
