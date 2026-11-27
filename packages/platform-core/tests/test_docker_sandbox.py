"""Real Docker smoke tests are opt-in and run only benign pinned fixtures."""

import os
from hashlib import sha256
from pathlib import Path

import pytest
from aeo_platform.sandbox import DockerSandbox, SandboxError, SandboxProfile
from pydantic import ValidationError


def profile(**changes):
    return SandboxProfile(
        **{
            "image_id": "sha256:" + "a" * 64,
            "entrypoint": "/bin/sh",
            "args": ("-c", "printf ok"),
            "timeout_seconds": 5,
            "memory_mb": 64,
            "cpu_limit": 1,
            "work_mb": 8,
            "max_output_bytes": 1024,
            **changes,
        }
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"image_id": "alpine:latest"},
        {"entrypoint": "/../bin/sh"},
        {"timeout_seconds": 0},
        {"work_mb": 64},
        {"max_output_bytes": 0},
        {"args": ("abc\x00def",)},
    ],
)
def test_profile_denies_unbounded_or_mutable_configuration(changes):
    with pytest.raises(ValidationError):
        profile(**changes)


def test_container_configuration_has_no_host_mounts_or_network():
    args = DockerSandbox._create_args("aeo-sandbox-test", profile())
    assert args[args.index("--network") + 1] == "none"
    assert "--read-only" in args and "--privileged" not in args
    assert "--volume" not in args and "--mount" not in args
    assert args[args.index("--cap-drop") + 1] == "ALL"
    assert args[args.index("--user") + 1] == "65534:65534"
    assert args[args.index("--pull") + 1] == "never"
    assert args[args.index("--memory") + 1] == "64m"
    assert args[args.index("--pids-limit") + 1] == "64"


@pytest.fixture
def docker_runner():
    binary = os.getenv("AEO_TEST_DOCKER_EXE")
    daemon = os.getenv("AEO_TEST_DOCKER_DAEMON")
    image = os.getenv("AEO_TEST_SANDBOX_IMAGE")
    if not all((binary, daemon, image)):
        pytest.skip("Set explicit local Docker executable/daemon/pinned Alpine fixture image")

    # Each script is a trusted fixed fixture, never derived from runtime input.
    class RecordingSandbox(DockerSandbox):
        created_names: list[str]

        async def _invoke(self, args, **kwargs):
            if args[0] == "create":
                self.created_names.append(args[args.index("--name") + 1])
            return await super()._invoke(args, **kwargs)

    runner = RecordingSandbox(
        Path(binary),
        daemon,
        {
            "isolation": profile(
                image_id=image,
                timeout_seconds=15,
                args=(
                    "-c",
                    'set -eu; test "$(id -u)" = 65534; '
                    'test "$(id -g)" = 65534; '
                    'grep -q "^CapEff:[[:space:]]*0000000000000000" /proc/self/status; '
                    'grep -q "^NoNewPrivs:[[:space:]]*1" /proc/self/status; '
                    "if touch /root-probe 2>/dev/null; then exit 8; fi; "
                    'test "$(ls /sys/class/net)" = lo; '
                    "cat > /work/input; cat /work/input",
                ),
            ),
            "timeout": profile(image_id=image, timeout_seconds=1, args=("-c", "sleep 10")),
            "overflow": profile(
                image_id=image, timeout_seconds=10, args=("-c", "head -c 16384 /dev/zero")
            ),
            "failed": profile(image_id=image, args=("-c", "printf failed; exit 7")),
        },
    )
    runner.created_names = []
    return runner


@pytest.mark.asyncio
async def test_real_container_isolation_and_binary_roundtrip(docker_runner):
    data = b"synthetic fixture input\x00\n"
    result = await docker_runner.run("isolation", data)
    assert result.exit_code == 0
    assert result.output == data
    assert result.output_digest == "sha256:" + sha256(data).hexdigest()
    result = await docker_runner.run("failed")
    assert result.exit_code == 7 and result.output == b"failed"


@pytest.mark.asyncio
async def test_real_timeout_output_limit_and_cleanup(docker_runner):
    with pytest.raises(SandboxError, match="sandbox_timeout"):
        await docker_runner.run("timeout")
    with pytest.raises(SandboxError, match="sandbox_output_limit"):
        await docker_runner.run("overflow")
    assert len(docker_runner.created_names) == 2
    for name in docker_runner.created_names:
        code, output = await docker_runner._invoke(
            ["ps", "-a", "--filter", f"name=^{name}$", "--format", "{{.Names}}"],
            timeout=10,
            limit=4096,
        )
        assert code == 0 and not output.strip()
