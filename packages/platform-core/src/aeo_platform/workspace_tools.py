"""Typed, mission-bound repository tools for the durable RuntimeToolGateway.

All mutations are bounded copy-on-write of an isolated, immutable-byte snapshot.
Only the trusted scheduler constructs a workspace. The model cannot choose a
repository, branch, image, process arguments, host path, or test oracle.
"""

import asyncio
import json
import math
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from aeo_contracts.authority import RuntimeFacts
from aeo_contracts.budgets import BudgetUnits
from aeo_contracts.governance import (
    ActionKind,
    ActionRequest,
    ActionTarget,
    CommitSHA,
    DataClass,
    Digest,
    Environment,
    FrozenContract,
    RiskClass,
    contract_digest,
    digest_tool_arguments,
)
from aeo_contracts.missions import MissionState
from aeo_contracts.runtime import RuntimeBinding, RuntimeReason, RuntimeToolOutput
from aeo_contracts.verification import TestStatus
from pydantic import Field, StringConstraints, model_validator
from sqlalchemy import func, select

from aeo_platform.docker_case_verifier import CLIAssertion, DockerCLIExecutor
from aeo_platform.git_workspace import (
    GitSnapshot,
    GitSnapshotLoader,
    WorkspaceDenied,
    canonical_path,
    make_diff,
    validate_changes,
)
from aeo_platform.runtime_authority import RuntimeAccess, RuntimeDenied
from aeo_platform.runtime_protocol import scan_egress, sha256_bytes
from aeo_platform.runtime_tool_authority import ToolExecutionResult

PathText = Annotated[str, StringConstraints(min_length=1, max_length=180)]
Query = Annotated[str, StringConstraints(min_length=1, max_length=128)]
MAX_OUTPUT_BYTES = 12000


class SnapshotArgs(FrozenContract):
    base_commit: CommitSHA
    workspace_digest: Digest


class ListArgs(SnapshotArgs):
    prefix: Annotated[str, StringConstraints(max_length=180)] = ""


class ReadArgs(SnapshotArgs):
    path: PathText
    start_line: Annotated[int, Field(strict=True, ge=1, le=65536)] = 1
    line_count: Annotated[int, Field(strict=True, ge=1, le=200)] = 100


class SearchArgs(ListArgs):
    query: Query


class PatchArgs(SnapshotArgs):
    path: PathText
    # None denotes file creation; exact digest required for replacement/deletion.
    preimage_digest: Digest | None
    # None denotes deletion. Empty string is a real empty file.
    replacement: Annotated[str, StringConstraints(max_length=6000)] | None = Field(repr=False)

    @model_validator(mode="after")
    def valid_operation(self):
        if self.preimage_digest is None and self.replacement is None:
            raise ValueError("Creation requires replacement content")
        return self


class DiffArgs(SnapshotArgs):
    pass


class RunTestsArgs(SnapshotArgs):
    command_ref: Annotated[
        str, StringConstraints(pattern=r"^test:[A-Za-z0-9][A-Za-z0-9_.-]{0,119}$")
    ]


@dataclass(frozen=True, slots=True, repr=False)
class PublicTest:
    """Explicit trusted public smoke case, not the hidden acceptance registry."""

    command_ref: str
    executor: DockerCLIExecutor
    case: CLIAssertion
    tenant_id: UUID
    asset_id: UUID
    authority_epoch: int


@dataclass(frozen=True, slots=True, repr=False)
class WorkspaceLease:
    binding: RuntimeBinding
    branch: str | None
    protected_paths: tuple[str, ...]
    max_changed_files: int
    data_class: DataClass
    expires_at: datetime


@dataclass(slots=True, repr=False)
class MissionWorkspace:
    """Single-worker ephemeral lease. Not a durable cross-worker lease manager."""

    lease: WorkspaceLease
    baseline: GitSnapshot
    _candidate: GitSnapshot = field(init=False, repr=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    _closed: bool = field(default=False, init=False)
    _executed: set[UUID] = field(default_factory=set, init=False, repr=False)

    def __post_init__(self):
        if (
            not self.baseline.files
            or self.lease.expires_at.tzinfo is None
            or self.lease.data_class not in (DataClass.INTERNAL, DataClass.PUBLIC)
            or type(self.lease.max_changed_files) is not int
            or not 0 <= self.lease.max_changed_files <= 256
            or (self.lease.branch is None and self.lease.max_changed_files != 0)
            or datetime.now(UTC) >= self.lease.expires_at
        ):
            raise WorkspaceDenied("invalid_workspace_lease")
        self._candidate = self.baseline

    @classmethod
    def open(
        cls,
        binding: RuntimeBinding,
        access: RuntimeAccess,
        baseline: GitSnapshot,
        *,
        additional_protected_paths: tuple[str, ...] = (),
    ):
        mission, warrant = access.mission, access.mission.warrant
        if (
            warrant is None
            or mission.spec.tenant_id != binding.tenant_id
            or mission.spec.id != binding.mission_id
            or mission.spec.target.asset_id != binding.asset_id
            or warrant.principal != binding.principal
            or warrant.base_commit != baseline.base_commit
            or warrant.version != binding.warrant_version
            or warrant.plan_version != binding.plan_version
            or warrant.policy_version != binding.policy_version
            or mission.spec.goal_id != binding.goal_id
            or mission.spec.goal_version != binding.goal_version
        ):
            raise WorkspaceDenied("workspace_binding_mismatch")
        return cls(
            WorkspaceLease(
                binding=binding,
                branch=warrant.branch,
                protected_paths=tuple(
                    dict.fromkeys(
                        warrant.protected_paths
                        + mission.spec.constraints.protected_paths
                        + additional_protected_paths
                    )
                ),
                max_changed_files=min(256, mission.spec.constraints.max_changed_files),
                data_class=access.asset_data_class,
                expires_at=access.deadline,
            ),
            baseline,
        )

    def check(self):
        if self._closed or datetime.now(UTC) >= self.lease.expires_at:
            raise WorkspaceDenied("workspace_lease_expired")

    def close(self):
        self._closed = True

    def freeze(self) -> tuple[bytes, bytes]:
        """Trusted handoff only: immutable baseline and candidate archive bytes."""
        self.check()
        validate_changes(
            self.baseline, self._candidate, self.lease.protected_paths, self.lease.max_changed_files
        )
        return self.baseline.artifact, self._candidate.artifact

    @property
    def digest(self):
        self.check()
        return self._candidate.digest


@dataclass(frozen=True, slots=True, repr=False)
class LocalRepository:
    tenant_id: UUID
    asset_id: UUID
    loader: GitSnapshotLoader


@dataclass(frozen=True, slots=True, repr=False)
class LocalRepositoryRegistry:
    """Operator-owned exact tenant/asset mapping; no arbitrary path selection."""

    repositories: tuple[LocalRepository, ...]

    def __post_init__(self):
        if (
            type(self.repositories) is not tuple
            or len(self.repositories) > 10000
            or len({(row.tenant_id, row.asset_id) for row in self.repositories})
            != len(self.repositories)
            or any(not isinstance(row.loader, GitSnapshotLoader) for row in self.repositories)
        ):
            raise WorkspaceDenied("invalid_repository_registry")

    async def open_workspace(
        self, authority, binding: RuntimeBinding, *, additional_protected_paths=()
    ) -> MissionWorkspace:
        row = next(
            (
                row
                for row in self.repositories
                if row.tenant_id == binding.tenant_id and row.asset_id == binding.asset_id
            ),
            None,
        )
        if row is None:
            raise WorkspaceDenied("repository_not_provisioned")
        access = await authority.check(binding)
        warrant = access.mission.warrant
        if warrant is None:
            raise WorkspaceDenied("workspace_binding_mismatch")
        baseline = await row.loader.load(warrant.base_commit)
        fresh = await authority.check(binding)
        if fresh.grant_digest != access.grant_digest:
            raise WorkspaceDenied("workspace_binding_mismatch")
        return MissionWorkspace.open(
            binding, fresh, baseline, additional_protected_paths=additional_protected_paths
        )


@dataclass(frozen=True, slots=True, repr=False)
class _Plan:
    target: ActionTarget
    candidate: GitSnapshot
    output: str | None = field(repr=False)
    public_test: PublicTest | None = None


def _bounded_json(value: object) -> str:
    output = json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    if len(output.encode("utf-8")) > MAX_OUTPUT_BYTES:
        raise WorkspaceDenied("tool_output_limit")
    scan_egress(output)
    return output


@dataclass(frozen=True, slots=True, repr=False)
class WorkspaceTool:
    name: str
    description: str
    kind: ActionKind
    argument_model: type
    workspace: MissionWorkspace
    public_tests: tuple[PublicTest, ...] = ()

    def _validate_access(self, binding: RuntimeBinding, access: RuntimeAccess):
        lease = self.workspace.lease
        warrant = access.mission.warrant
        spec = access.mission.spec
        if (
            binding != lease.binding
            or warrant is None
            or warrant.base_commit != self.workspace.baseline.base_commit
            or warrant.branch != lease.branch
            or warrant.principal != binding.principal
            or access.asset_data_class != lease.data_class
            or spec.constraints.max_changed_files < lease.max_changed_files
            or not set(warrant.protected_paths + spec.constraints.protected_paths)
            <= set(lease.protected_paths)
        ):
            raise WorkspaceDenied("workspace_binding_mismatch")

    def _plan(self, arguments: SnapshotArgs) -> _Plan:
        workspace = self.workspace
        workspace.check()
        binding = workspace.lease.binding
        current = workspace._candidate
        if (
            type(arguments) is not self.argument_model
            or arguments.base_commit != workspace.baseline.base_commit
            or arguments.workspace_digest != current.digest
        ):
            raise WorkspaceDenied("workspace_preimage_mismatch")
        files = current.as_dict()
        protected = workspace.lease.protected_paths
        maximum = workspace.lease.max_changed_files
        validate_changes(workspace.baseline, current, protected, maximum)
        paths = ()
        candidate = current
        output = None
        public_test = None

        if isinstance(arguments, SearchArgs):
            prefix = canonical_path(arguments.prefix) if arguments.prefix else ""
            paths = tuple(
                path
                for path in files
                if not prefix or path == prefix or path.startswith(prefix + "/")
            )
            matches = []
            truncated = False
            for path in paths:
                for index, line in enumerate(files[path].decode("utf-8").splitlines(), 1):
                    if arguments.query in line:
                        if len(matches) >= 40:
                            truncated = True
                            break
                        matches.append({"path": path, "line": index, "text": line[:200]})
                if truncated:
                    break
            output = _bounded_json(
                {"matches": matches, "truncated": truncated, "workspace_digest": current.digest}
            )
        elif isinstance(arguments, ListArgs):
            prefix = canonical_path(arguments.prefix) if arguments.prefix else ""
            paths = tuple(
                path
                for path in files
                if not prefix or path == prefix or path.startswith(prefix + "/")
            )
            output = _bounded_json(
                {
                    "files": [
                        {
                            "path": path,
                            "digest": sha256_bytes(files[path]),
                            "bytes": len(files[path]),
                        }
                        for path in paths
                    ],
                    "workspace_digest": current.digest,
                }
            )
        elif isinstance(arguments, ReadArgs):
            path = canonical_path(arguments.path)
            if path not in files:
                raise WorkspaceDenied("file_unavailable")
            paths = (path,)
            lines = files[path].decode("utf-8").splitlines(keepends=True)
            start = arguments.start_line - 1
            output = _bounded_json(
                {
                    "path": path,
                    "start_line": arguments.start_line,
                    "total_lines": len(lines),
                    "content": "".join(lines[start : start + arguments.line_count]),
                    "digest": sha256_bytes(files[path]),
                    "workspace_digest": current.digest,
                }
            )
        elif isinstance(arguments, PatchArgs):
            path = canonical_path(arguments.path)
            previous = files.get(path)
            actual = sha256_bytes(previous) if previous is not None else None
            if actual != arguments.preimage_digest or workspace.lease.branch is None:
                raise WorkspaceDenied("file_preimage_mismatch")
            # Always check the requested path, including reverts and no-op edits.
            from aeo_platform.governance import _protected

            if _protected(path, protected):
                raise WorkspaceDenied("protected_path")
            if arguments.replacement is None:
                del files[path]
            else:
                files[path] = arguments.replacement.encode("utf-8")
            candidate = GitSnapshot.from_files(current.base_commit, files)
            if not candidate.files or candidate.digest == current.digest:
                raise WorkspaceDenied("empty_or_noop_patch")
            paths = tuple(
                sorted(
                    set(validate_changes(workspace.baseline, candidate, protected, maximum))
                    | {path}
                )
            )
            output = _bounded_json(
                {
                    "workspace_digest": candidate.digest,
                    "changed_files": len(
                        validate_changes(
                            workspace.baseline,
                            candidate,
                            protected,
                            maximum,
                        )
                    ),
                }
            )
        elif isinstance(arguments, DiffArgs):
            paths = validate_changes(workspace.baseline, current, protected, maximum)
            output = _bounded_json(
                {"workspace_digest": current.digest, "diff": make_diff(workspace.baseline, current)}
            )
        elif isinstance(arguments, RunTestsArgs):
            public_test = next(
                (test for test in self.public_tests if test.command_ref == arguments.command_ref),
                None,
            )
            if (
                public_test is None
                or public_test.tenant_id != binding.tenant_id
                or public_test.asset_id != binding.asset_id
                or public_test.authority_epoch != binding.authority_epoch
                or public_test.executor.entrypoint not in files
                or (
                    binding.resource_lease_id is not None
                    and not public_test.executor.custody_matches(
                        binding, phase=MissionState.EXECUTING
                    )
                )
            ):
                raise WorkspaceDenied("unregistered_test")
            paths = validate_changes(workspace.baseline, current, protected, maximum)
            # Entry point is part of the resolved target; no caller-selected command.
            paths = tuple(sorted(set(paths) | {public_test.executor.entrypoint}))
        else:
            raise WorkspaceDenied("invalid_tool_arguments")

        if not paths:
            # The evaluator requires a concrete path for READ_CODE. An empty
            # result can be bound to the already-validated immutable snapshot.
            paths = (current.files[0].path,)
        target = ActionTarget(
            kind=self.kind,
            asset_id=binding.asset_id,
            environment=Environment.SANDBOX,
            args_digest=digest_tool_arguments(arguments.model_dump(mode="json")),
            base_commit=current.base_commit,
            branch=workspace.lease.branch,
            paths=paths,
            artifact_digest=candidate.digest,
        )
        return _Plan(target, candidate, output, public_test)

    async def prepare(self, binding, access, arguments):
        try:
            self._validate_access(binding, access)
            plan = self._plan(arguments)
            if plan.public_test is not None:
                # An actual local image check; no container starts during prepare.
                await plan.public_test.executor.attest()
            return plan.target
        except Exception:
            raise RuntimeDenied(RuntimeReason.TOOL_DENIED) from None

    def _request_matches(self, request: ActionRequest, plan: _Plan):
        binding = self.workspace.lease.binding
        return (
            request.principal == binding.principal
            and request.mission_id == binding.mission_id
            and request.goal_id == binding.goal_id
            and request.plan_version == binding.plan_version
            and request.policy_version == binding.policy_version
            and request.warrant_version == binding.warrant_version
            and request.target == plan.target
        )

    async def resolve_facts(self, session, *, request, phase, arguments):
        try:
            plan = self._plan(arguments)
            if not self._request_matches(request, plan) or self.workspace._lock.locked():
                return None
            if plan.public_test is not None:
                await plan.public_test.executor.attest()
            now = await session.scalar(select(func.clock_timestamp()))
            if now >= self.workspace.lease.expires_at:
                return None
            # Actual canonical bytes were resolved, CAS checked, and all changes
            # checked above. Data-only tools never execute repository code. The
            # runner uses the exact attested no-mount/no-network Docker profile.
            # The lock is process-local; no cross-worker lease is asserted.
            seconds = 60 if plan.public_test is not None else 2
            return RuntimeFacts(
                request_digest=contract_digest(request),
                args_digest=plan.target.args_digest,
                observed_at=now,
                expires_at=min(now + timedelta(seconds=20), self.workspace.lease.expires_at),
                risk=RiskClass.R0 if self.kind == ActionKind.READ_CODE else RiskClass.R1,
                tool_args_validated=True,
                canonical_paths_verified=True,
                sandbox_attested=True,
                data_policy_allowed=True,
                lease_available=True,
                rate_available=True,
                evidence_ready=True,
                reservation=BudgetUnits(cost_microusd=0, requests=1, steps=1, seconds=seconds),
            )
        except Exception:
            return None

    async def execute(self, request, arguments, permit, *, current):
        started = time.monotonic()
        workspace = self.workspace
        async with workspace._lock:
            try:
                workspace.check()
                plan = self._plan(arguments)
                binding = workspace.lease.binding
                if (
                    not self._request_matches(request, plan)
                    or permit.binding.request_digest != contract_digest(request)
                    or permit.binding.artifact_digest != plan.target.artifact_digest
                    or permit.binding.tenant_id != binding.tenant_id
                    or permit.binding.principal_id != binding.principal.id
                    or permit.binding.mission_id != binding.mission_id
                    or permit.binding.authority_epoch != binding.authority_epoch
                    or permit.permit_id in workspace._executed
                    or not await current()
                ):
                    raise WorkspaceDenied("workspace_permit_denied")
                workspace._executed.add(permit.permit_id)
                if plan.public_test:
                    status = await plan.public_test.executor.run_case(
                        plan.candidate.artifact,
                        plan.public_test.case,
                        current=current,
                    )
                    output = _bounded_json(
                        {
                            "workspace_digest": plan.candidate.digest,
                            "command_ref": plan.public_test.command_ref,
                            "status": status.value,
                            "acceptance": False,
                        }
                    )
                    if status not in (TestStatus.PASSED, TestStatus.FAILED, TestStatus.ERROR):
                        raise WorkspaceDenied("invalid_test_status")
                else:
                    output = plan.output
                # Local synchronous CAS assignment, no await between final
                # validation and mutation. Already-revoked permits cannot run;
                # this does not undo actions admitted immediately before revocation.
                if not await current():
                    raise WorkspaceDenied("workspace_permit_revoked")
                workspace.check()
                if isinstance(arguments, PatchArgs):
                    workspace._candidate = plan.candidate
                if output is None:
                    raise WorkspaceDenied("tool_output_missing")
                return ToolExecutionResult(
                    output=RuntimeToolOutput(data_class=workspace.lease.data_class, content=output),
                    actual=BudgetUnits(
                        cost_microusd=0,
                        requests=1,
                        steps=1,
                        seconds=max(1, math.ceil(time.monotonic() - started)),
                    ),
                    cost_measured=False,
                )
            except Exception:
                raise RuntimeDenied(RuntimeReason.TOOL_DENIED) from None


def workspace_tools(
    workspace: MissionWorkspace,
    *,
    public_tests: tuple[PublicTest, ...] = (),
) -> tuple[WorkspaceTool, ...]:
    if (
        type(public_tests) is not tuple
        or len(public_tests) > 8
        or len({test.command_ref for test in public_tests}) != len(public_tests)
    ):
        raise WorkspaceDenied("invalid_public_test_registry")
    binding = workspace.lease.binding
    for test in public_tests:
        if (
            test.tenant_id != binding.tenant_id
            or test.asset_id != binding.asset_id
            or test.authority_epoch != binding.authority_epoch
            or not isinstance(test.executor, DockerCLIExecutor)
            or (
                binding.resource_lease_id is not None
                and not test.executor.custody_matches(binding, phase=MissionState.EXECUTING)
            )
        ):
            raise WorkspaceDenied("invalid_public_test_registry")
    definitions = [
        (
            "list_files",
            "List files and their immutable content digests in a scoped repository prefix.",
            ActionKind.READ_CODE,
            ListArgs,
        ),
        (
            "read_file",
            "Read a bounded line range from an exact repository file.",
            ActionKind.READ_CODE,
            ReadArgs,
        ),
        (
            "search_code",
            "Literal case-sensitive search of the scoped snapshot, bounded results.",
            ActionKind.READ_CODE,
            SearchArgs,
        ),
        (
            "apply_patch",
            "Replace, create or delete one regular text file using exact workspace and file preimage digests.",
            ActionKind.BRANCH_PATCH,
            PatchArgs,
        ),
        (
            "git_diff",
            "Unified text diff of immutable baseline versus candidate.",
            ActionKind.READ_CODE,
            DiffArgs,
        ),
    ]
    if public_tests:
        definitions.append(
            (
                "run_tests",
                "Run an operator-registered public smoke test on the exact candidate.",
                ActionKind.RUN_TESTS,
                RunTestsArgs,
            )
        )
    return tuple(
        WorkspaceTool(name, desc, kind, args, workspace, public_tests)
        for name, desc, kind, args in definitions
    )
