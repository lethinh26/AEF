"""Host-side, operator-composed Docker sandbox for approved immutable profiles.

No model-supplied shell, image, mount, environment or network configuration.
This is a bounded container runner, not a hardened multi-tenant isolation proof.
"""

import asyncio
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator


class SandboxError(RuntimeError):
    pass


class SandboxProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    image_id: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    entrypoint: str = Field(pattern=r"^/[A-Za-z0-9_./-]+$", max_length=160)
    args: tuple[str, ...] = Field(max_length=32)
    timeout_seconds: int = Field(strict=True, ge=1, le=600)
    memory_mb: int = Field(strict=True, ge=64, le=2048)
    cpu_limit: int = Field(strict=True, ge=1, le=4)
    work_mb: int = Field(strict=True, ge=1, le=128)
    max_output_bytes: int = Field(strict=True, ge=1024, le=4 * 1024 * 1024)

    @model_validator(mode="after")
    def bounded_arguments(self):
        if any(len(arg) > 8192 or "\x00" in arg for arg in self.args):
            raise ValueError("Invalid trusted profile arguments")
        if ".." in self.entrypoint.split("/"):
            raise ValueError("Entrypoint must be canonical")
        if self.work_mb >= self.memory_mb:
            raise ValueError("Workspace quota must be smaller than memory cap")
        return self


@dataclass(frozen=True, slots=True)
class SandboxResult:
    exit_code: int
    output: bytes
    output_digest: str
    image_id: str


class DockerSandbox:
    """Only trusted service composition may supply the immutable profile registry."""

    def __init__(
        self, docker_executable: Path, daemon: str, profiles: Mapping[str, SandboxProfile]
    ):
        if not docker_executable.is_absolute() or not docker_executable.is_file():
            raise ValueError("Use an absolute operator-installed Docker executable")
        if not (
            re.fullmatch(r"npipe:////\./pipe/[A-Za-z0-9_-]+", daemon)
            or daemon == "unix:///var/run/docker.sock"
        ):
            raise ValueError("Only explicitly configured local Docker daemons are supported")
        self._docker = str(docker_executable)
        self._daemon = daemon
        self._profiles = MappingProxyType(
            {
                key: SandboxProfile.model_validate(profile.model_dump())
                for key, profile in profiles.items()
            }
        )
        # The daemon is explicit and no DOCKER_HOST, auth config or application
        # credentials are inherited. A local Docker CLI may require OS paths.
        self._env = {
            key: value
            for key, value in os.environ.items()
            if key.upper() in {"SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "TEMP", "TMP"}
        }

    async def _invoke(
        self, args: list[str], *, timeout: float, limit: int, data: bytes = b""
    ) -> tuple[int, bytes]:
        process = await asyncio.create_subprocess_exec(
            self._docker,
            "--host",
            self._daemon,
            *args,
            env=self._env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        output = bytearray()

        async def receive():
            while chunk := await process.stdout.read(8192):
                if len(output) + len(chunk) > limit:
                    raise SandboxError("sandbox_output_limit")
                output.extend(chunk)

        async def send():
            try:
                process.stdin.write(data)
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                if data:
                    raise SandboxError("sandbox_input_incomplete") from None
            finally:
                process.stdin.close()

        tasks = [
            asyncio.create_task(receive()),
            asyncio.create_task(send()),
            asyncio.create_task(process.wait()),
        ]
        try:
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=timeout)
        except TimeoutError:
            raise SandboxError("sandbox_timeout") from None
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass

                # Keep draining discarded bytes so a full pipe cannot hang wait.
                async def discard_and_wait():
                    while await process.stdout.read(8192):
                        pass
                    await process.wait()

                try:
                    await asyncio.wait_for(discard_and_wait(), timeout=5)
                except TimeoutError:
                    raise SandboxError("sandbox_cli_cleanup_unconfirmed") from None
        return process.returncode, bytes(output)

    @staticmethod
    def _create_args(name: str, p: SandboxProfile) -> list[str]:
        return [
            "create",
            "--name",
            name,
            "--pull",
            "never",
            "--interactive",
            "--label",
            "aeo.sandbox=true",
            "--network",
            "none",
            "--read-only",
            "--user",
            "65534:65534",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            "--no-healthcheck",
            "--pids-limit",
            "64",
            "--memory",
            f"{p.memory_mb}m",
            "--memory-swap",
            f"{p.memory_mb}m",
            "--cpus",
            str(p.cpu_limit),
            "--ulimit",
            "nofile=128:128",
            "--shm-size",
            "4m",
            "--log-driver",
            "none",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,nodev,size=8m,mode=1777",
            "--tmpfs",
            f"/work:rw,nosuid,nodev,size={p.work_mb}m,uid=65534,gid=65534,mode=0700",
            "--workdir",
            "/work",
            "--entrypoint",
            p.entrypoint,
            p.image_id,
            *p.args,
        ]

    async def _cleanup(self, name: str):
        # Remove only our randomly generated name. No broad prune or shared
        # container cleanup. A missing/unreachable daemon must fail closed.
        code, _ = await self._invoke(["rm", "-f", name], timeout=10, limit=4096)
        if code != 0:
            code, output = await self._invoke(
                ["ps", "-a", "--filter", f"name=^{name}$", "--format", "{{.Names}}"],
                timeout=10,
                limit=4096,
            )
            if code != 0 or output.strip():
                raise SandboxError("sandbox_cleanup_unconfirmed")

    async def run(self, profile_id: str, data: bytes = b"") -> SandboxResult:
        if (
            profile_id not in self._profiles
            or not isinstance(data, bytes)
            or len(data) > 4 * 1024 * 1024
        ):
            raise SandboxError("sandbox_profile_or_input_denied")
        profile = self._profiles[profile_id]
        # Image VOLUME declarations would implicitly add writable mounts.
        code, volumes = await self._invoke(
            ["image", "inspect", "--format", "{{json .Config.Volumes}}", profile.image_id],
            timeout=10,
            limit=4096,
        )
        if code != 0 or volumes.strip() not in {b"null", b"{}"}:
            raise SandboxError("sandbox_image_not_approved")
        name = "aeo-sandbox-" + uuid4().hex
        try:
            code, _ = await self._invoke(self._create_args(name, profile), timeout=30, limit=4096)
            if code != 0:
                raise SandboxError("sandbox_create_failed")
            # docker start --attach --interactive relays process exit status.
            code, output = await self._invoke(
                ["start", "--attach", "--interactive", name],
                timeout=profile.timeout_seconds,
                limit=profile.max_output_bytes,
                data=data,
            )
            # Check real exit status from the daemon, including OOM. A CLI
            # transport failure is not a trusted candidate result.
            status, state = await self._invoke(
                [
                    "inspect",
                    "--format",
                    "{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}}",
                    name,
                ],
                timeout=10,
                limit=1024,
            )
            if status != 0 or state.strip() != f"exited {code} false".encode():
                raise SandboxError("sandbox_result_unconfirmed")
            return SandboxResult(
                code, output, "sha256:" + sha256(output).hexdigest(), profile.image_id
            )
        finally:
            # Also run cleanup after timeout, cancellation and output overflow.
            cleanup = asyncio.create_task(self._cleanup(name))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
                raise
