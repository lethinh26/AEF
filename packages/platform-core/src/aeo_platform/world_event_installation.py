"""Install exact signed-world sources from protected operator-owned mounts.

No request-supplied source mapping or secret path is ever accepted.
"""

from pathlib import Path

from aeo_contracts.governance import FrozenContract
from aeo_contracts.world_events import SourceBinding
from pydantic import ConfigDict, Field, model_validator

from aeo_platform.provider_secrets import MountName, _read_mount
from aeo_platform.world_events import SignedWorldIngress, SignedWorldIngressRegistry


class WorldInstallationError(ValueError):
    """Sanitized installation error."""


class SignedSourceMount(FrozenContract):
    binding: SourceBinding
    secret_mount_name: MountName = Field(repr=False)


class WorldEventManifest(FrozenContract):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    sources: tuple[SignedSourceMount, ...] = Field(min_length=1, max_length=32, repr=False)

    @model_validator(mode="after")
    def unique_installations(self):
        if len({row.binding.source_id for row in self.sources}) != len(self.sources) or len(
            {row.secret_mount_name for row in self.sources}
        ) != len(self.sources):
            raise ValueError("Distinct source and secret mounts required")
        return self


def compose_world_ingress(manifest, mounted_keys):
    """Internal pure composition of already protected configuration and bytes."""
    try:
        manifest = WorldEventManifest.model_validate(manifest.model_dump(mode="python"))
        if set(mounted_keys) != {row.secret_mount_name for row in manifest.sources}:
            raise WorldInstallationError("world_mount_mismatch")
        return SignedWorldIngressRegistry(
            tuple(
                SignedWorldIngress(
                    authenticated_principal=row.binding.collector,
                    binding=row.binding,
                    secret=mounted_keys[row.secret_mount_name],
                )
                for row in manifest.sources
            )
        )
    except Exception:
        raise WorldInstallationError("invalid_world_installation") from None


def load_world_ingress(manifest_name: str):
    root = Path("/run/secrets")
    try:
        manifest = WorldEventManifest.model_validate_json(_read_mount(root, manifest_name, 65536))
        if manifest_name in {row.secret_mount_name for row in manifest.sources}:
            raise WorldInstallationError("world_mount_alias")
        # Raw key bytes are intentional: no whitespace stripping or ambiguous
        # normalization changes the HMAC protocol. Files must contain exactly
        # the configured source's 32-128 byte secret.
        keys = {
            row.secret_mount_name: _read_mount(root, row.secret_mount_name, 128)
            for row in manifest.sources
        }
        return compose_world_ingress(manifest, keys)
    except Exception:
        raise WorldInstallationError("world_installation_unavailable") from None
