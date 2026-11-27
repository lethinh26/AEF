import asyncio
import hashlib
from functools import lru_cache
from pathlib import PurePosixPath

import boto3
from botocore.config import Config

from aeo_platform.config import get_settings


def validate_object_key(key: str) -> str:
    path = PurePosixPath(key)
    if not key or path.is_absolute() or ".." in path.parts or "\\" in key:
        raise ValueError("Object key must be a non-empty relative path without traversal")
    return key


@lru_cache
def get_s3_client():
    settings = get_settings()
    return boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint_url,
        aws_access_key_id=settings.s3_access_key,
        aws_secret_access_key=settings.s3_secret_key,
        region_name="us-east-1",
        config=Config(
            signature_version="s3v4",
            connect_timeout=10,
            read_timeout=30,
            retries={"max_attempts": 3, "mode": "standard"},
        ),
    )


async def _run_s3_call_despite_cancellation(function, **kwargs):
    operation = asyncio.create_task(asyncio.to_thread(function, **kwargs))
    cancellation_requested = False
    while not operation.done():
        try:
            await asyncio.shield(operation)
        except asyncio.CancelledError:
            cancellation_requested = True
    if cancellation_requested:
        try:
            operation.result()
        except BaseException:
            pass
        raise asyncio.CancelledError
    return operation.result()


class ArtifactStore:
    """S3-compatible artifact storage; metadata and digests live in PostgreSQL."""

    def __init__(self, bucket: str | None = None) -> None:
        self.bucket = bucket or get_settings().s3_bucket

    async def put_bytes(
        self,
        key: str,
        body: bytes,
        *,
        content_type: str,
        sha256: str,
    ) -> str:
        safe_key = validate_object_key(key)
        actual_sha256 = hashlib.sha256(body).hexdigest()
        if actual_sha256 != sha256:
            raise ValueError("Artifact payload does not match its declared SHA-256 digest")
        await _run_s3_call_despite_cancellation(
            get_s3_client().put_object,
            Bucket=self.bucket,
            Key=safe_key,
            Body=body,
            ContentType=content_type,
            Metadata={"sha256": sha256},
        )
        return safe_key

    async def delete_object(self, key: str) -> None:
        safe_key = validate_object_key(key)
        # Keep the reservation row lock held until the non-cancellable S3 delete
        # finishes, even if the cleanup task receives repeated cancellation.
        await _run_s3_call_despite_cancellation(
            get_s3_client().delete_object,
            Bucket=self.bucket,
            Key=safe_key,
        )

    async def get_bytes(self, key: str, *, max_bytes: int | None = None) -> bytes:
        safe_key = validate_object_key(key)

        def download() -> bytes:
            response = get_s3_client().get_object(Bucket=self.bucket, Key=safe_key)
            stream = response["Body"]
            try:
                if max_bytes is None:
                    return stream.read()
                if max_bytes < 1 or response.get("ContentLength", max_bytes + 1) > max_bytes:
                    raise ValueError("Artifact exceeds read limit")
                body = stream.read(max_bytes + 1)
                if len(body) > max_bytes:
                    raise ValueError("Artifact exceeds read limit")
                return body
            finally:
                stream.close()

        return await asyncio.to_thread(download)
