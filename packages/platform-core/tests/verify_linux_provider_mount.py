"""Standalone smoke test executed inside an isolated Linux Python container."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from aeo_platform.provider_secrets import (
    MountedProviderSecrets,
    ProviderMountManifest,
    SecretMount,
    SecretMountError,
    _read_mount,
)


async def main():
    tenant = uuid4()
    with TemporaryDirectory() as directory:
        root = Path(directory)
        mount = root / "fixture"
        mount.write_text("synthetic-only\n", encoding="utf-8")
        mount.chmod(0o400)
        resolver = MountedProviderSecrets(
            ProviderMountManifest(
                secrets=(
                    SecretMount(
                        tenant_id=tenant, reference="secret://fixture/key", mount_name="fixture"
                    ),
                ),
                approved_profile_digests=(),
            ),
            root,
        )
        assert (
            await resolver.resolve(tenant, "secret://fixture/key")
        ).get_secret_value() == "synthetic-only"
        link = root / "alias"
        link.symlink_to(mount)
        for name, size in (("alias", 100), ("../fixture", 100), ("fixture", 1)):
            try:
                _read_mount(root, name, size)
            except SecretMountError:
                pass
            else:
                raise AssertionError("Unsafe mount read was accepted")
        mount.chmod(0o666)
        try:
            _read_mount(root, "fixture", 100)
        except SecretMountError:
            pass
        else:
            raise AssertionError("Writable secret mount accepted")
    print("Linux mounted-secret checks passed")


if __name__ == "__main__":
    asyncio.run(main())
