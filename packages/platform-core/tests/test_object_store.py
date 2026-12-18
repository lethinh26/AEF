import asyncio
import hashlib
import threading
from types import SimpleNamespace

import pytest
from aeo_platform.object_store import ArtifactStore, validate_object_key


@pytest.mark.parametrize("key", ["../secret", "/absolute/path", "a/../../secret", "a\\b", ""])
def test_object_key_rejects_path_traversal(key: str) -> None:
    with pytest.raises(ValueError):
        validate_object_key(key)


def test_object_key_accepts_scoped_relative_key() -> None:
    assert validate_object_key("tenant-1/artifacts/report.json") == "tenant-1/artifacts/report.json"


@pytest.mark.asyncio
async def test_artifact_store_rejects_a_mismatched_content_digest() -> None:
    payload = b"content"
    store = ArtifactStore(bucket="test-bucket")

    with pytest.raises(ValueError, match="SHA-256"):
        await store.put_bytes(
            "artifacts/content.json",
            payload,
            content_type="application/json",
            sha256=hashlib.sha256(b"different").hexdigest(),
        )


@pytest.mark.asyncio
async def test_artifact_store_waits_for_s3_delete_before_propagating_cancellation(monkeypatch) -> None:
    started = threading.Event()
    finish_delete = threading.Event()
    completed = threading.Event()

    def fake_delete(**_kwargs):
        started.set()
        finish_delete.wait(timeout=5)
        completed.set()

    monkeypatch.setattr(
        "aeo_platform.object_store.get_s3_client",
        lambda: SimpleNamespace(delete_object=fake_delete),
    )
    deletion = asyncio.create_task(ArtifactStore(bucket="test-bucket").delete_object("safe/key"))
    try:
        assert await asyncio.wait_for(asyncio.to_thread(started.wait, 2), timeout=3)
        deletion.cancel()
        await asyncio.sleep(0)
        deletion.cancel()
        finish_delete.set()

        with pytest.raises(asyncio.CancelledError):
            await deletion
        assert completed.is_set()
    finally:
        finish_delete.set()
