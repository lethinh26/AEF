"""Create one reviewed GitHub ref from a private, disposable Git object store."""

import asyncio
import os
import signal
from base64 import b64encode
from contextlib import suppress

from aeo_contracts.pr_delivery import PRDeliveryPins
from aeo_platform.local_git_delivery import DisposableGitRemote, _safe_env
from aeo_platform.local_verified_delivery import VerifiedDeliveryDenied
from aeo_platform.provider_secrets import _read_mount


async def _push(staging, pins, token):
    staging._check_root()
    ref = f"refs/heads/{pins.target.branch}"
    url = f"https://github.com/{pins.repository}.git"
    auth = b64encode(b"x-access-token:" + token).decode("ascii")
    env = _safe_env()
    env.update(
        GIT_ALLOW_PROTOCOL="https",
        GIT_CONFIG_COUNT="1",
        GIT_CONFIG_KEY_0=f"http.{url}.extraHeader",
        GIT_CONFIG_VALUE_0=f"Authorization: Basic {auth}",
    )
    process = await asyncio.create_subprocess_exec(
        str(staging._git_executable),
        "--no-pager",
        "--git-dir",
        str(staging.path),
        "-c",
        "http.followRedirects=false",
        "-c",
        "http.sslVerify=true",
        "-c",
        "credential.helper=",
        "-c",
        "core.hooksPath=" + os.devnull,
        "push",
        "--porcelain",
        "--no-verify",
        f"--force-with-lease={ref}:",
        url,
        f"{pins.head_commit}:{ref}",
        cwd=staging.path,
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=os.name == "posix",
    )
    try:
        output = bytearray()
        while chunk := await process.stdout.read(8192):
            output.extend(chunk)
            if len(output) > 65536:
                raise VerifiedDeliveryDenied("branch_creation_unconfirmed")
        await process.wait()
    except BaseException:
        with suppress(ProcessLookupError):
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        await process.communicate()
        raise
    created = f"*\t{pins.head_commit}:{ref}\t".encode("ascii")
    if process.returncode or not any(line.startswith(created) for line in output.splitlines()):
        raise VerifiedDeliveryDenied("branch_creation_unconfirmed")


async def publish_branch(runtime, remote, loader, root, mount, pr_token):
    pins = PRDeliveryPins.model_validate(runtime.pins.model_dump(mode="python"))
    if (
        pins.target.branch != f"aeo/{pins.mission_id}"
        or pins.repository.casefold().startswith("fixture/")
        or len(pins.head_commit) != 40
        or len(pins.target.base_commit) != 40
    ):
        raise VerifiedDeliveryDenied("branch_publication_scope_denied")
    staging = await DisposableGitRemote.create(
        loader,
        runtime.material.baseline,
        tenant_id=pins.tenant_id,
        mission_id=pins.mission_id,
        target=pins.target,
    )
    try:
        await staging.publish(pins, runtime.material.head)

        token = (await asyncio.to_thread(_read_mount, root, mount, 8192)).rstrip(b"\r\n")
        if not token or any(not 33 <= byte <= 126 for byte in token):
            raise VerifiedDeliveryDenied("invalid_publisher_token")
        if token == pr_token.rstrip(b"\r\n"):
            raise VerifiedDeliveryDenied("publisher_token_alias")

        await runtime.publish_github_branch(remote, lambda: _push(staging, pins, token))
    finally:
        staging.close()
