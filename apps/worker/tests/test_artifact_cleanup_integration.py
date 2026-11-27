import asyncio
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from aeo_platform.models import (
    ArtifactMetadata,
    ArtifactUploadReservation,
    Observation,
    Organization,
    OutboxEvent,
)
from aeo_worker.artifact_cleanup import collect_expired_artifact_uploads
from aeo_worker.github_sync import upload_reserved_artifacts
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DATABASE_URL = os.getenv("AEO_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    DATABASE_URL is None,
    reason="Set AEO_TEST_DATABASE_URL to run PostgreSQL integration tests",
)


class RecordingArtifactStore:
    def __init__(self) -> None:
        self.upload_attempts: list[str] = []
        self.deleted: list[str] = []

    async def put_bytes(self, key, _body, *, content_type, sha256) -> str:
        self.upload_attempts.append(key)
        if key.endswith("partial-failure.json"):
            raise RuntimeError("simulated object-store failure")
        return key

    async def delete_object(self, key: str) -> None:
        self.deleted.append(key)


@pytest.mark.asyncio
async def test_expired_upload_cleanup_preserves_all_references_and_removes_orphans() -> None:
    engine = create_async_engine(DATABASE_URL)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    tenant_id = uuid4()
    other_tenant_id = uuid4()
    now = datetime.now(UTC)
    metadata_key = "github/shared/repo/observations/aa/metadata.json"
    observation_key = "github/shared/repo/observations/bb/observation.json"
    outbox_key = "github/shared/repo/observations/cc/outbox.json"
    orphan_key = "github/shared/repo/observations/dd/orphan.json"
    partial_success_key = "github/shared/repo/observations/ee/partial-success.json"
    partial_failure_key = "github/shared/repo/observations/ff/partial-failure.json"
    all_keys = {
        metadata_key,
        observation_key,
        outbox_key,
        orphan_key,
        partial_success_key,
        partial_failure_key,
    }
    store = RecordingArtifactStore()

    try:
        async with session_factory() as session:
            async with session.begin():
                session.add_all(
                    [
                        Organization(
                            id=tenant_id,
                            slug=f"artifact-cleanup-{tenant_id.hex}",
                            name="Artifact Cleanup Test",
                        ),
                        Organization(
                            id=other_tenant_id,
                            slug=f"artifact-cleanup-other-{other_tenant_id.hex}",
                            name="Artifact Cleanup Shared Reference Test",
                        ),
                    ]
                )
                await session.flush()
                session.add(
                    ArtifactMetadata(
                        id=uuid4(),
                        tenant_id=other_tenant_id,
                        storage_key=metadata_key,
                        media_type="application/json",
                        size_bytes=1,
                        sha256="a" * 64,
                        classification="internal",
                    )
                )
                session.add(
                    Observation(
                        id=uuid4(),
                        tenant_id=tenant_id,
                        source_key="github:shared/repo",
                        source_event_id="observation-reference",
                        event_type="github.issue.observed",
                        observed_at=now,
                        payload_ref=f"artifact://{observation_key}",
                        payload_digest=f"sha256:{'b' * 64}",
                    )
                )
                session.add(
                    OutboxEvent(
                        id=uuid4(),
                        event_type="test.artifact.reference",
                        event_version=1,
                        aggregate_type="test",
                        aggregate_id=uuid4(),
                        aggregate_version=1,
                        tenant_id=tenant_id,
                        occurred_at=now,
                        observed_at=now,
                        actor="test",
                        correlation_id=uuid4(),
                        payload={},
                        payload_ref=f"artifact://{outbox_key}",
                        payload_digest=f"sha256:{'c' * 64}",
                    )
                )
                session.add_all(
                    [
                        ArtifactUploadReservation(
                            storage_key=key,
                            expires_at=now - timedelta(hours=1),
                        )
                        for key in (metadata_key, observation_key, outbox_key, orphan_key)
                    ]
                    + [
                        ArtifactUploadReservation(
                            storage_key=key,
                            expires_at=now + timedelta(hours=24),
                        )
                        for key in (partial_success_key, partial_failure_key)
                    ]
                )

        with pytest.raises(RuntimeError, match="simulated object-store failure"):
            await upload_reserved_artifacts(
                store,
                {
                    partial_success_key: b"uploaded",
                    partial_failure_key: b"failed",
                },
                session_factory=session_factory,
            )
        assert set(store.upload_attempts) == {partial_success_key, partial_failure_key}

        async with session_factory() as session:
            async with session.begin():
                reservations_after_partial_failure = await session.scalars(
                    select(ArtifactUploadReservation.storage_key).where(
                        ArtifactUploadReservation.storage_key.in_(
                            (partial_success_key, partial_failure_key)
                        )
                    )
                )
                assert set(reservations_after_partial_failure) == {
                    partial_success_key,
                    partial_failure_key,
                }
                await session.execute(
                    update(ArtifactUploadReservation)
                    .where(
                        ArtifactUploadReservation.storage_key.in_(
                            (partial_success_key, partial_failure_key)
                        )
                    )
                    .values(expires_at=now - timedelta(seconds=1))
                )

        deleted, retained = await collect_expired_artifact_uploads(
            session_factory,
            store=store,
            now=now,
            limit=20,
        )

        assert deleted == 3
        assert retained == 3
        assert set(store.deleted) == {
            orphan_key,
            partial_success_key,
            partial_failure_key,
        }
        assert not (all_keys - {orphan_key, partial_success_key, partial_failure_key}) & set(
            store.deleted
        )

        async with session_factory() as session:
            remaining = await session.scalars(
                select(ArtifactUploadReservation.storage_key).where(
                    ArtifactUploadReservation.storage_key.in_(all_keys)
                )
            )
            assert list(remaining) == []
    finally:
        async with session_factory() as session:
            async with session.begin():
                await session.execute(
                    delete(OutboxEvent).where(OutboxEvent.tenant_id == tenant_id)
                )
                await session.execute(
                    delete(Observation).where(Observation.tenant_id == tenant_id)
                )
                await session.execute(
                    delete(ArtifactMetadata).where(ArtifactMetadata.tenant_id == other_tenant_id)
                )
                await session.execute(
                    delete(ArtifactUploadReservation).where(
                        ArtifactUploadReservation.storage_key.in_(all_keys)
                    )
                )
                await session.execute(
                    delete(Organization).where(
                        Organization.id.in_((tenant_id, other_tenant_id))
                    )
                )
        await engine.dispose()


@pytest.mark.asyncio
async def test_cleanup_skips_expired_reservation_while_put_is_in_flight() -> None:
    engine = create_async_engine(DATABASE_URL)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    storage_key = "github/concurrent/repo/observations/aa/in-flight.json"
    started = asyncio.Event()
    finish_upload = asyncio.Event()

    class BlockingStore:
        def __init__(self) -> None:
            self.deleted: list[str] = []

        async def put_bytes(self, _key, _body, *, content_type, sha256) -> str:
            started.set()
            await finish_upload.wait()
            return storage_key

        async def delete_object(self, key: str) -> None:
            self.deleted.append(key)

    store = BlockingStore()
    try:
        async with session_factory() as session:
            async with session.begin():
                session.add(
                    ArtifactUploadReservation(
                        storage_key=storage_key,
                        expires_at=now - timedelta(seconds=1),
                    )
                )

        upload = asyncio.create_task(
            upload_reserved_artifacts(
                store,
                {storage_key: b"payload"},
                session_factory=session_factory,
            )
        )
        await started.wait()

        deleted, retained = await collect_expired_artifact_uploads(
            session_factory,
            store=store,
            now=now + timedelta(hours=1),
        )
        assert (deleted, retained) == (0, 0)
        assert store.deleted == []

        finish_upload.set()
        await upload

        async with session_factory() as session:
            renewed_expiry = await session.scalar(
                select(ArtifactUploadReservation.expires_at).where(
                    ArtifactUploadReservation.storage_key == storage_key
                )
            )
            assert renewed_expiry is not None
            assert renewed_expiry >= now + timedelta(hours=23)

        deleted, retained = await collect_expired_artifact_uploads(
            session_factory,
            store=store,
            now=now + timedelta(hours=1),
        )
        assert (deleted, retained) == (0, 0)

        async with session_factory() as session:
            async with session.begin():
                await session.execute(
                    update(ArtifactUploadReservation)
                    .where(ArtifactUploadReservation.storage_key == storage_key)
                    .values(expires_at=now - timedelta(seconds=1))
                )

        deleted, retained = await collect_expired_artifact_uploads(
            session_factory,
            store=store,
            now=now + timedelta(hours=1),
        )
        assert (deleted, retained) == (1, 0)
        assert store.deleted == [storage_key]
    finally:
        finish_upload.set()
        async with session_factory() as session:
            async with session.begin():
                await session.execute(
                    delete(ArtifactUploadReservation).where(
                        ArtifactUploadReservation.storage_key == storage_key
                    )
                )
        await engine.dispose()
