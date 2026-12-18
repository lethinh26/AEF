# Bounded local Docker runner

`aeo_platform.sandbox.DockerSandbox` is a host-side trusted service boundary.
The operator supplies an absolute Docker binary, explicit local daemon and
immutable profile registry. Runtime input is only a registered profile key and
at most 4 MiB of stdin bytes. No caller-supplied image, mount, host command,
environment, network or shell arguments are accepted.

Each invocation inspects its pinned local image ID and refuses image-declared
volumes. It creates a uniquely named container with no network, no host bind
mounts, read-only root, non-root UID/GID 65534, dropped capabilities, no-new-
privileges, bounded tmpfs workspace, CPU/memory/PID/file descriptor limits,
disabled health checks and no persistent Docker log driver. Output is bounded
in memory. The attached process has a wall-clock timeout; the runner checks
the daemon's actual exit status/OOM status before returning bytes and a hash.
Only its own generated container name is removed, including on timeout,
overflow and cancellation. An unconfirmed cleanup is an error, not success.

## Local verification

Opt-in integration tests require an already available, trusted Alpine image,
an explicit local Docker daemon, and the installed Docker binary. Set
`AEO_TEST_DOCKER_EXE`, `AEO_TEST_DOCKER_DAEMON` and
`AEO_TEST_SANDBOX_IMAGE` (full sha256 image ID). Run:

```powershell
uv run --no-sync pytest -q packages/platform-core/tests/test_docker_sandbox.py
```

Tests execute fixed benign scripts inside actual containers: check UID/GID,
effective capabilities, no-new-privileges, read-only root and only loopback;
round-trip synthetic binary stdin via the bounded workspace; verify a nonzero
exit, timeout, output cap and removal of the fixture's own containers.

## Remaining boundaries

The operator must approve image contents (including image-default environment
and installed programs); never bake credentials into images. This runner
intentionally has no egress, repository mounts or artifact upload. It is not
a multi-tenant security boundary against hostile executable code: Docker's
host kernel/daemon and default security profile must be secured separately.
Production needs durable leases/TTL janitor for host crashes or daemon
unavailability, explicit sandbox policy and trusted Tool Gateway integration,
pinned repository snapshot and protected test oracle custody, budget settlement,
artifact extraction, controlled egress where approved, and independent review
of the deployment threat model. Do not give agent containers access to the
Docker daemon. This code does not satisfy the production verification gate or
grant a mission permission to execute code.
