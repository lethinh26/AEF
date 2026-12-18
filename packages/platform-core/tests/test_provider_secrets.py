"""Only synthetic mounts; actual mount reads supported on Linux/POSIX."""

import os
from uuid import uuid4

import pytest
from aeo_platform.provider_secrets import (
    MountedProviderSecrets,
    ProviderMountManifest,
    SecretMount,
    SecretMountError,
    _read_mount,
)
from pydantic import ValidationError


def test_manifest_denies_duplicate_and_shared_mounts():
    tenant = uuid4()
    entry = SecretMount(
        tenant_id=tenant, reference="secret://provider/key", mount_name="provider-key"
    )
    with pytest.raises(ValidationError):
        ProviderMountManifest(secrets=(entry, entry), approved_profile_digests=())
    with pytest.raises(ValidationError):
        ProviderMountManifest(
            secrets=(entry, entry.model_copy(update={"tenant_id": uuid4()})),
            approved_profile_digests=(),
        )
    with pytest.raises(ValidationError):
        SecretMount(tenant_id=tenant, reference="secret://provider/key", mount_name="../key")


async def test_unknown_tenant_or_ref_never_opens_mount(tmp_path):
    tenant = uuid4()
    manifest = ProviderMountManifest(
        secrets=(
            SecretMount(tenant_id=tenant, reference="secret://provider/key", mount_name="fixture"),
        ),
        approved_profile_digests=(),
    )
    resolver = MountedProviderSecrets(manifest, tmp_path)
    with pytest.raises(SecretMountError, match="reference unavailable"):
        await resolver.resolve(uuid4(), "secret://provider/key")
    with pytest.raises(SecretMountError, match="reference unavailable"):
        await resolver.resolve(tenant, "secret://provider/other")


async def test_mount_read_or_platform_fail_closed(tmp_path):
    tenant = uuid4()
    manifest = ProviderMountManifest(
        secrets=(
            SecretMount(tenant_id=tenant, reference="secret://provider/key", mount_name="fixture"),
        ),
        approved_profile_digests=(),
    )
    root = tmp_path / "mounts"
    root.mkdir(mode=0o700)
    fixture = root / "fixture"
    fixture.write_text("synthetic-fixture-only\n", encoding="utf-8")
    fixture.chmod(0o400)
    resolver = MountedProviderSecrets(manifest, root)
    if not (
        hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY") and os.open in os.supports_dir_fd
    ):
        with pytest.raises(SecretMountError):
            await resolver.resolve(tenant, "secret://provider/key")
        return
    assert (
        await resolver.resolve(tenant, "secret://provider/key")
    ).get_secret_value() == "synthetic-fixture-only"
    (root / "link").symlink_to(fixture)
    with pytest.raises(SecretMountError):
        _read_mount(root, "link", 100)
    with pytest.raises(SecretMountError):
        _read_mount(root, "fixture", 1)
    fixture.chmod(0o666)
    with pytest.raises(SecretMountError):
        _read_mount(root, "fixture", 100)
