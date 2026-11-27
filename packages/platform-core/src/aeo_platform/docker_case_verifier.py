"""Actual isolated CLI tests with a protected host-side assertion oracle.

Only a registered entrypoint inside the approved immutable Docker image is
executed. The candidate does not produce the test report or receive expected
outputs, hidden case identifiers, owner credentials, or a host mount.
"""

import asyncio
import io
import tarfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated
from uuid import UUID

from aeo_contracts.governance import FrozenContract, Principal, PrincipalType
from aeo_contracts.verification import (
    MAX_ORACLE_BYTES,
    CaseID,
    ParsedTestResult,
    RunnerProfile,
    RunnerReceipt,
    TestCaseResult,
    TestStatus,
)
from pydantic import Field, StringConstraints, model_validator

from aeo_platform.git_workspace import (
    GitSnapshot,
    _archive_entry,
    canonical_path,
    validate_changes,
)
from aeo_platform.runtime_protocol import sha256_bytes
from aeo_platform.sandbox import DockerSandbox, SandboxError, SandboxProfile
from aeo_platform.test_reports import counts_from_cases, parse_json_bytes
from aeo_platform.verification import RunnerOutput, RunRequest

_MAX_CASES = 8
_PROFILE = "protected-cli"
_MAX_CASE_BYTES = 4096


class CLIAssertion(FrozenContract):
    case_id: CaseID
    stdin: Annotated[str, StringConstraints(max_length=_MAX_CASE_BYTES)] = Field(repr=False)
    stdout: Annotated[str, StringConstraints(max_length=_MAX_CASE_BYTES)] = Field(repr=False)

    @model_validator(mode="after")
    def byte_limits(self):
        if max(len(self.stdin.encode("utf-8")), len(self.stdout.encode("utf-8"))) > _MAX_CASE_BYTES:
            raise ValueError("CLI assertion byte limit")
        return self


class CLIOracle(FrozenContract):
    """Owner-only test inputs and exact expected stdout; no model-supplied report."""

    cases: tuple[CLIAssertion, ...] = Field(min_length=1, max_length=_MAX_CASES)

    @model_validator(mode="after")
    def unique_cases(self):
        if len({case.case_id for case in self.cases}) != len(self.cases):
            raise ValueError("Duplicate case IDs")
        return self


def _script(entrypoint: str) -> str:
    # canonical_path admits only ASCII alphanumerics, dots, underscores, slashes
    # and hyphens; the entrypoint is fixed operator configuration, not model data.
    canonical_path(entrypoint)
    return (
        "set -eu; umask 077; "
        'test "$(id -u)" = 65534; test "$(id -g)" = 65534; '
        'grep -q "^CapEff:[[:space:]]*0000000000000000" /proc/self/status; '
        'grep -q "^NoNewPrivs:[[:space:]]*1" /proc/self/status; '
        'test "$(ls /sys/class/net)" = lo; '
        "mkdir /work/bundle /work/snapshot; "
        "cat > /work/bundle.tar; tar -xf /work/bundle.tar -C /work/bundle; "
        "cd /work/bundle; sha256sum -c digest > /dev/null; "
        "tar -xf candidate.tar -C /work/snapshot; "
        "test -f /work/snapshot/repo/" + entrypoint + "; "
        "cd /work/snapshot/repo; "
        "exec /bin/sh ./" + entrypoint + " < /work/bundle/case_input"
    )


def cli_sandbox_profile(
    image_id: str, entrypoint: str, *, timeout_seconds: int = 10
) -> SandboxProfile:
    return SandboxProfile(
        image_id=image_id,
        entrypoint="/bin/sh",
        args=("-c", _script(entrypoint)),
        timeout_seconds=timeout_seconds,
        memory_mb=64,
        cpu_limit=1,
        work_mb=8,
        max_output_bytes=8192,
    )


def _bundle(snapshot: GitSnapshot, stdin: bytes) -> bytes:
    if type(stdin) is not bytes or len(stdin) > _MAX_CASE_BYTES:
        raise SandboxError("case_input_limit")
    artifact = snapshot.artifact
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        _archive_entry(archive, "candidate.tar", artifact)
        _archive_entry(archive, "case_input", stdin)
        _archive_entry(
            archive, "digest", (snapshot.digest[7:] + "  candidate.tar\n").encode("ascii")
        )
    payload = data.getvalue()
    if len(payload) > 4 * 1024 * 1024:
        raise SandboxError("case_input_limit")
    return payload


@dataclass(frozen=True, slots=True, repr=False)
class DockerCLIExecutor:
    sandbox: DockerSandbox
    image_id: str
    entrypoint: str
    timeout_seconds: int
    require_custody: bool = False

    @classmethod
    def create(
        cls,
        executable: Path,
        daemon: str,
        *,
        image_id: str,
        entrypoint: str,
        timeout_seconds: int = 10,
        require_custody: bool = False,
    ):
        profile = cli_sandbox_profile(image_id, entrypoint, timeout_seconds=timeout_seconds)
        return cls(
            DockerSandbox(executable, daemon, {_PROFILE: profile}),
            image_id,
            entrypoint,
            timeout_seconds,
            require_custody,
        )

    @property
    def version(self):
        # Includes exact immutable image and the fixed-entrypoint protocol.
        # Hash the whole operator-approved profile, not a mutable tag.
        from aeo_contracts.governance import digest_tool_arguments

        profile = cli_sandbox_profile(
            self.image_id, self.entrypoint, timeout_seconds=self.timeout_seconds
        )
        return "docker-cli@1/" + digest_tool_arguments(profile.model_dump(mode="json"))[7:]

    def _profile_current(self):
        expected = cli_sandbox_profile(
            self.image_id, self.entrypoint, timeout_seconds=self.timeout_seconds
        )
        if (
            not isinstance(self.sandbox, DockerSandbox)
            or self.sandbox._profiles.get(_PROFILE) != expected
        ):
            raise SandboxError("case_profile_mismatch")

    def bind_custody(self, *, root, sessions, binding, executor, coordinator, phase):
        """Bind the immutable profile to one allocated execution role.

        A profile template is never mutated or reused as a mission runner.
        Import lazily because workspace custody itself imports this module.
        """
        from aeo_platform.sandbox_custody import (
            CustodiedDockerSandbox,
            PostgresSandboxAdmission,
            SandboxJournal,
        )

        self._profile_current()
        if isinstance(self.sandbox, CustodiedDockerSandbox):
            raise SandboxError("case_custody_already_bound")
        admission = PostgresSandboxAdmission(sessions, binding, executor, coordinator, phase)
        journal = SandboxJournal(root, binding, executor)
        return replace(
            self,
            require_custody=True,
            sandbox=CustodiedDockerSandbox(
                Path(self.sandbox._docker),
                self.sandbox._daemon,
                self.sandbox._profiles,
                journal=journal,
                admission=admission,
            ),
        )

    def custody_matches(
        self, binding, *, executor=None, coordinator=None, phase=None, sessions=None
    ):
        """Require the bound installed admission, not a synthetic boolean."""
        from aeo_platform.sandbox_custody import (
            CustodiedDockerSandbox,
            PostgresSandboxAdmission,
        )

        sandbox = self.sandbox
        if not isinstance(sandbox, CustodiedDockerSandbox):
            return False
        journal, admission = sandbox._journal, sandbox._admission
        return (
            isinstance(admission, PostgresSandboxAdmission)
            and journal.binding == admission.binding == binding
            and journal.executor == admission.executor
            and (executor is None or journal.executor == executor)
            and (coordinator is None or admission.coordinator == coordinator)
            and (phase is None or admission.phase == phase)
            and (sessions is None or admission.sessions is sessions)
        )

    async def attest(self):
        """Check pinned local image before authorization; runner repeats at execution."""
        self._profile_current()
        code, volumes = await self.sandbox._invoke(
            ["image", "inspect", "--format", "{{json .Config.Volumes}}", self.image_id],
            timeout=5,
            limit=4096,
        )
        if code != 0 or volumes.strip() not in (b"null", b"{}"):
            raise SandboxError("case_image_unavailable")

    async def run_case(
        self,
        artifact: bytes,
        case: CLIAssertion,
        *,
        current: Callable[[], Awaitable[bool]] | None = None,
    ) -> TestStatus:
        self._profile_current()
        snapshot = GitSnapshot.parse(artifact)
        if self.entrypoint not in snapshot.as_dict():
            return TestStatus.ERROR
        if current is not None and not await current():
            raise SandboxError("case_authority_revoked")
        from aeo_platform.sandbox_custody import CustodiedDockerSandbox

        payload = _bundle(snapshot, case.stdin.encode("utf-8"))
        if isinstance(self.sandbox, CustodiedDockerSandbox):
            if current is None:
                raise SandboxError("case_action_authority_missing")
            task = asyncio.create_task(self.sandbox.run(_PROFILE, payload, current=current))
        else:
            if self.require_custody:
                raise SandboxError("case_bound_custody_required")
            # Explicit standalone low-level sandbox fixture; installed mission
            # composition binds all three roles before any execution.
            task = asyncio.create_task(self.sandbox.run(_PROFILE, payload))
        try:
            while not task.done():
                await asyncio.wait((task,), timeout=0.5)
                if current is not None and not await current():
                    raise SandboxError("case_authority_revoked")
            result = await task
            if result.image_id != self.image_id or result.output_digest != sha256_bytes(
                result.output
            ):
                raise SandboxError("case_receipt_mismatch")
            if result.exit_code != 0:
                return TestStatus.ERROR
            return (
                TestStatus.PASSED
                if result.output == case.stdout.encode("utf-8")
                else TestStatus.FAILED
            )
        finally:
            # Cancellation propagates to DockerSandbox's own confirmed removal.
            if not task.done():
                task.cancel()
            observed = (await asyncio.gather(task, return_exceptions=True))[0]
            if isinstance(observed, SandboxError):
                # The installed sandbox emits bounded reason codes, not raw
                # daemon responses. Preserve the specific custody failure.
                raise observed from None
            if isinstance(observed, Exception):
                raise SandboxError("case_execution_unconfirmed") from None


@dataclass(frozen=True, slots=True, repr=False)
class DockerProtectedRunner:
    identity: Principal
    executor: DockerCLIExecutor = field(repr=False)
    tenant_id: UUID
    asset_id: UUID
    mission_id: UUID
    authority_epoch: int
    executor_principal: Principal
    goal_version: int
    plan_version: int
    policy_version: int
    warrant_version: int
    base_commit: str
    input_digest: str
    protected_paths: tuple[str, ...]
    max_changed_files: int

    @property
    def profile(self) -> RunnerProfile:
        return RunnerProfile.SANDBOX_STRUCTURED_V1

    async def run_async(
        self,
        request: RunRequest,
        *,
        current: Callable[[], Awaitable[bool]] | None = None,
    ) -> RunnerOutput:
        registration = request.registration
        if (
            self.identity.type != PrincipalType.SERVICE_WORKER
            or self.identity.tenant_id != request.binding.tenant_id
            or request.binding.tenant_id != self.tenant_id
            or request.binding.asset_id != self.asset_id
            or request.binding.mission_id != self.mission_id
            or request.binding.authority_epoch != self.authority_epoch
            or request.binding.executor != self.executor_principal
            or request.binding.goal_version != self.goal_version
            or request.binding.plan_version != self.plan_version
            or request.binding.policy_version != self.policy_version
            or request.binding.warrant_version != self.warrant_version
            or request.binding.input_digest != self.input_digest
            or registration.runner_id != self.identity.id
            or registration.profile != self.profile
            or registration.runner_version != self.executor.version
            or registration.tenant_id != request.binding.tenant_id
            or registration.asset_id != request.binding.asset_id
            or registration.authority_epoch != request.binding.authority_epoch
            or request.pin.registration_digest != registration.digest
            or request.pin.oracle_digest != sha256_bytes(request.oracle)
            or sha256_bytes(request.input_bytes) != request.binding.input_digest
            or sha256_bytes(request.artifact) != request.binding.artifact_digest
            or self.identity.id == request.binding.executor.id
        ):
            raise SandboxError("verification_binding_mismatch")
        baseline = GitSnapshot.parse(request.input_bytes)
        candidate = GitSnapshot.parse(request.artifact)
        if (
            baseline.base_commit != candidate.base_commit
            or baseline.base_commit != self.base_commit
        ):
            raise SandboxError("verification_base_mismatch")
        validate_changes(baseline, candidate, self.protected_paths, self.max_changed_files)
        oracle = CLIOracle.model_validate(
            parse_json_bytes(request.oracle, max_bytes=MAX_ORACLE_BYTES)
        )
        if set(case.case_id for case in oracle.cases) != set(registration.required_case_ids):
            raise SandboxError("verification_case_mismatch")
        started = datetime.now(UTC)
        remaining = (request.deadline - started).total_seconds()
        if remaining <= 0:
            raise SandboxError("verification_deadline")
        results = []
        async with asyncio.timeout(remaining):
            for case in oracle.cases:
                # Host owns expected output and case ID. Only validated candidate
                # bytes + this input are sent; generated files are discarded.
                status = await self.executor.run_case(request.artifact, case, current=current)
                results.append(TestCaseResult(case_id=case.case_id, status=status))
        cases = tuple(results)
        parsed = ParsedTestResult(counts=counts_from_cases(cases), cases=cases)
        report = parsed.model_dump_json().encode("utf-8")
        return RunnerOutput(
            receipt=RunnerReceipt(
                run_id=request.run_id,
                binding=request.binding,
                pin=request.pin,
                runner=self.identity,
                profile=self.profile,
                runner_version=self.executor.version,
                started_at=started,
                finished_at=datetime.now(UTC),
                report_digest=sha256_bytes(report),
                exit_code=0 if parsed.counts.all_passed else 1,
            ),
            report=report,
        )

    def run(self, request: RunRequest) -> RunnerOutput:
        """Existing sync IndependentVerifier interface; call in dedicated verifier process."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self.run_async(request))
        raise SandboxError("use_dedicated_verifier_worker")
