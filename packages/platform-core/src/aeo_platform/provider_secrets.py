"""Explicit Linux mounted-secret resolver for trusted deployment composition.

Only an operator-supplied manifest maps tenant/reference pairs to flat mount
names. Request data never becomes a filesystem path. This adapter deliberately
fails closed on hosts without safe descriptor-relative, no-follow reads.
"""

import asyncio
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated
from uuid import UUID

from aeo_contracts.governance import Digest, FrozenContract
from aeo_contracts.providers import SecretReference
from pydantic import Field, SecretStr, StringConstraints, TypeAdapter, model_validator

from aeo_platform.provider_probe import ProviderProbe
from aeo_platform.provider_registry import AuthorizedProbeRunner
from aeo_platform.provider_transport import PinnedHTTPSTransport, SystemDNSResolver

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
MountName = Annotated[str, StringConstraints(pattern=_NAME.pattern)]


class SecretMount(FrozenContract):
    tenant_id: UUID
    reference: SecretReference = Field(repr=False)
    mount_name: MountName = Field(repr=False)


class ProviderMountManifest(FrozenContract):
    secrets: tuple[SecretMount, ...] = Field(max_length=200, repr=False)
    approved_profile_digests: tuple[Digest, ...] = Field(max_length=100)
    max_daily_probe_requests: Annotated[int, Field(strict=True, ge=1, le=10)] = 1

    @model_validator(mode="after")
    def distinct(self):
        # Never share a secret mount between different tenant/ref identities.
        keys = {(entry.tenant_id, entry.reference) for entry in self.secrets}
        mounts = {entry.mount_name for entry in self.secrets}
        if len(keys) != len(self.secrets) or len(mounts) != len(self.secrets):
            raise ValueError("Duplicate or shared secret mount")
        if len(set(self.approved_profile_digests)) != len(self.approved_profile_digests):
            raise ValueError("Duplicate profile digest")
        return self


class SecretMountError(ValueError):
    pass


def _read_mount(root: Path, name: str, cap: int) -> bytes:
    if not _NAME.fullmatch(name) or not (
        hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY") and os.open in os.supports_dir_fd
    ):
        raise SecretMountError("Protected secret mounts unavailable")
    root_fd = file_fd = None
    try:
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        root_stat = os.fstat(root_fd)
        if root_stat.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise SecretMountError("Unsafe secret directory")
        file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd)
        info = os.fstat(file_fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
            or info.st_nlink != 1
            or info.st_size > cap
        ):
            raise SecretMountError("Unsafe secret mount")
        data = bytearray()
        while len(data) <= cap:
            chunk = os.read(file_fd, min(4096, cap + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        if not data or len(data) > cap:
            raise SecretMountError("Invalid secret mount size")
        return bytes(data)
    except OSError:
        raise SecretMountError("Protected secret mount unavailable") from None
    finally:
        if file_fd is not None:
            os.close(file_fd)
        if root_fd is not None:
            os.close(root_fd)


@dataclass(frozen=True, slots=True, repr=False)
class MountedProviderSecrets:
    manifest: ProviderMountManifest
    root: Path = Path("/run/secrets")

    async def resolve(self, tenant_id: UUID, reference: str) -> SecretStr:
        entry = next(
            (
                item
                for item in self.manifest.secrets
                if item.tenant_id == tenant_id and item.reference == reference
            ),
            None,
        )
        if entry is None:
            raise SecretMountError("Secret reference unavailable")
        try:
            data = await asyncio.to_thread(_read_mount, self.root, entry.mount_name, 8192)
            value = data.decode("utf-8").rstrip("\r\n")
            if not value or "\x00" in value:
                raise SecretMountError("Invalid secret mount")
            return SecretStr(value)
        except UnicodeError:
            raise SecretMountError("Invalid secret mount") from None


def build_mounted_probe_runner(sessions, manifest_name: str) -> AuthorizedProbeRunner:
    """Called only by trusted process startup, no request-supplied configuration."""
    root = Path("/run/secrets")
    try:
        manifest = TypeAdapter(ProviderMountManifest).validate_json(
            _read_mount(root, manifest_name, 65536)
        )
    except Exception:
        raise SecretMountError("Invalid deployment provider manifest") from None
    secrets = MountedProviderSecrets(manifest, root)
    return AuthorizedProbeRunner(
        sessions,
        ProviderProbe(secrets, SystemDNSResolver(), PinnedHTTPSTransport()),
        frozenset(manifest.approved_profile_digests),
        manifest.max_daily_probe_requests,
    )
