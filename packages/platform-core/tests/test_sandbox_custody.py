"""Local file durability and controlled Docker command/state tests.

No Docker daemon or external credentials are used. Hard-crash cases terminate
only the benign subprocess launched by this test, with a file-backed Docker
fixture preserving the external state across worker loss.
"""

import asyncio
import json
import os
import sys
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from aeo_contracts.governance import Principal, PrincipalType, contract_digest
from aeo_contracts.missions import MissionState
from aeo_contracts.portfolio import LeaseState, RepoAccess, ResourceLease
from aeo_contracts.runtime import RuntimeBinding
from aeo_contracts.verification import TestStatus as CaseStatus
from aeo_platform.docker_case_verifier import CLIAssertion, DockerCLIExecutor
from aeo_platform.git_workspace import GitSnapshot
from aeo_platform.sandbox import SandboxError, SandboxProfile
from aeo_platform.sandbox_custody import (
    CustodiedDockerSandbox,
    CustodyError,
    ObservationState,
    Phase,
    SandboxJournal,
    SandboxRecovery,
)
from runtime_test_fixtures import configuration
from sqlalchemy.ext.asyncio import async_sessionmaker

_IMAGE = "sha256:" + "a" * 64
_DAEMON = "unix:///var/run/docker.sock"


async def action_current():
    # Explicit synthetic action-specific gate; no production grant.
    return True


_PROFILE = SandboxProfile(
    image_id=_IMAGE,
    entrypoint="/bin/sh",
    args=("-c", "printf ok"),
    timeout_seconds=5,
    memory_mb=64,
    cpu_limit=1,
    work_mb=8,
    max_output_bytes=1024,
)


@dataclass
class FixtureAdmission:
    """Synthetic admission only; this is not a PostgreSQL acceptance test."""

    binding: RuntimeBinding
    executor: Principal
    deny_at: int | None = None
    calls: int = 0

    async def current(self, seconds):
        self.calls += 1
        return self.deny_at is None or self.calls < self.deny_at


class ControlledSandbox(CustodiedDockerSandbox):
    """Exercise actual custody code with a deterministic persistent daemon fixture."""

    def __init__(self, root, binding, executor, *, mode="normal", admission=None):
        self.root = root
        self.state_path = root / "daemon.json"
        self.mode = mode
        self.commands = []
        self.daemon_id = "fixture-engine-123456"
        self.ready = asyncio.Event()
        self.journal = SandboxJournal(root / "journal", binding, executor)
        super().__init__(
            Path(sys.executable).resolve(),
            _DAEMON,
            {"fixed": _PROFILE},
            journal=self.journal,
            admission=admission or FixtureAdmission(binding, executor),
        )

    def _state(self):
        return json.loads(self.state_path.read_text()) if self.state_path.exists() else None

    def _save(self, state):
        self.state_path.write_text(json.dumps(state), encoding="utf-8")

    def _record(self):
        return self.journal.load(self.journal.operation_ids()[-1])

    async def _wait_for_crash(self):
        (self.root / "ready").write_text("ready")
        self.ready.set()
        await asyncio.Event().wait()

    async def _invoke(self, args, *, timeout, limit, data=b""):
        args = tuple(args)
        self.commands.append(args)
        assert timeout > 0 and limit > 0
        state = self._state()
        if args == ("info", "--format", "{{.ID}}"):
            return 0, self.daemon_id.encode() + b"\n"
        if args[:2] == ("image", "inspect"):
            assert args[-1] == _IMAGE
            return 0, b"null\n"
        if args[0] == "create":
            record = self._record()
            intent = record.intent
            assert not record.events
            assert args[args.index("--name") + 1] == intent.name
            assert args[args.index("--network") + 1] == "none"
            assert args[args.index("--pull") + 1] == "never"
            assert "--privileged" not in args and "--mount" not in args
            labels = dict(
                args[i + 1].split("=", 1) for i, arg in enumerate(args) if arg == "--label"
            )
            assert labels == intent.labels
            assert state is None
            if self.mode == "missing_create":
                return 1, b"fixture response unavailable"
            state = {
                "id": intent.operation_id.hex * 2,
                "name": "/" + intent.name,
                "image": intent.image_id,
                "status": "created",
                "running": False,
                "paused": False,
                "restarting": False,
                "pid": 0,
                "exit_code": 0,
                "oom_killed": False,
                "restart_policy": "no",
                "auto_remove": False,
                **labels,
            }
            if self.mode == "foreign_label":
                state["aeo.custody"] = "sha256:" + "b" * 64
            self._save(state)
            if self.mode == "crash_create":
                await self._wait_for_crash()
            if self.mode == "lose_create":
                raise TimeoutError("fixture lost create response")
            return 0, state["id"].encode() + b"\n"
        if args[:2] == ("container", "ls"):
            assert "--all" in args and "--no-trunc" in args
            selection = args[args.index("--filter") + 1]
            if state and selection in ("id=" + state["id"], "name=^" + state["name"] + "$"):
                return 0, state["id"].encode() + b"\n"
            return 0, b""
        if args[:2] == ("container", "inspect"):
            assert args[-1] == state["id"]
            template = args[args.index("--format") + 1]
            assert ".Config.Env" not in template and ".Config.Cmd" not in template
            assert all(
                '{{json (index .Config.Labels "' + key + '")}}' in template
                for key in self._record().intent.labels
            )
            return 0, json.dumps(state).encode() + b"\n"
        if args[0] == "start":
            assert args == ("start", "--attach", "--interactive", state["id"])
            assert self._record().last_phase is Phase.START_REQUESTED
            state.update(status="running", running=True, pid=1234)
            self._save(state)
            self.ready.set()
            if self.mode == "crash_start":
                await self._wait_for_crash()
            if self.mode == "block_start":
                await asyncio.Event().wait()
            state.update(status="exited", running=False, pid=0)
            self._save(state)
            return 0, data
        if args[:2] == ("container", "rm"):
            assert state is not None
            assert args == ("container", "rm", "--force", state["id"])
            assert self._record().container_id == state["id"]
            self.state_path.unlink()
            if self.mode == "lose_remove":
                raise TimeoutError("fixture lost remove response")
            return 0, args[-1].encode()
        raise AssertionError("Unexpected Docker command")

    @property
    def writes(self):
        return [
            args
            for args in self.commands
            if args[0] in {"create", "start"} or args[:2] == ("container", "rm")
        ]


def scope(root):
    (root / "journal").mkdir(mode=0o700)
    binding, _, _ = configuration()
    binding = binding.model_copy(
        update={
            "resource_lease_id": uuid4(),
            "resource_lease_fence": 9,
        }
    )
    executor = Principal(
        id=uuid4(),
        tenant_id=binding.tenant_id,
        type=PrincipalType.SERVICE_WORKER,
    )
    return binding, executor


async def test_fsynced_intent_and_exact_identity_survive_new_instance(tmp_path):
    binding, executor = scope(tmp_path)
    sandbox = ControlledSandbox(tmp_path, binding, executor, mode="lose_remove")
    result = await sandbox.run("fixed", b"synthetic secret-shaped input", current=action_current)
    assert result.output == b"synthetic secret-shaped input"
    record = sandbox._record()
    assert [event.phase for event in record.events] == list(Phase)
    assert record.events[2].output_digest == result.output_digest
    assert record.events[3].observation.state is ObservationState.IDENTIFIED_ABSENT
    assert [args[0] for args in sandbox.writes] == ["create", "start", "container"]
    assert sandbox.writes[-1][-1] == record.container_id
    reopened = ControlledSandbox(tmp_path, binding, executor)
    assert reopened._record() == record
    observation = await reopened.recovery.observe(record.intent.operation_id)
    assert observation.state is ObservationState.IDENTIFIED_ABSENT
    assert not reopened.writes
    assert all(
        b"synthetic secret-shaped input" not in path.read_bytes()
        for path in (tmp_path / "journal").rglob("*.json")
    )
    # A fully observed removal permits a next, distinct operation.
    await reopened.run("fixed", b"another synthetic input", current=action_current)
    assert len(reopened.journal.operation_ids()) == 2
    assert reopened._record().intent.operation_id != record.intent.operation_id


async def test_unknown_create_absence_blocks_new_operation(tmp_path):
    binding, executor = scope(tmp_path)
    sandbox = ControlledSandbox(tmp_path, binding, executor, mode="missing_create")
    with pytest.raises(CustodyError, match="sandbox_create_unconfirmed"):
        await sandbox.run("fixed", current=action_current)
    record = sandbox._record()
    assert not record.events and record.container_id is None
    fresh = ControlledSandbox(tmp_path, binding, executor)
    observation = await fresh.recovery.observe(record.intent.operation_id)
    assert observation.state is ObservationState.UNKNOWN_CREATE
    assert observation.container_id is None
    with pytest.raises(CustodyError, match="sandbox_previous_operation_unresolved"):
        await fresh.run("fixed", current=action_current)
    assert not fresh.writes
    assert len(fresh.journal.operation_ids()) == 1


async def test_response_loss_with_created_identity_cleans_up_only_owned_id(tmp_path):
    binding, executor = scope(tmp_path)
    sandbox = ControlledSandbox(tmp_path, binding, executor, mode="lose_create")
    with pytest.raises(TimeoutError):
        await sandbox.run("fixed", current=action_current)
    record = sandbox._record()
    assert [event.phase for event in record.events] == [
        Phase.IDENTIFIED,
        Phase.REMOVAL_OBSERVED,
    ]
    assert [args[0] for args in sandbox.writes] == ["create", "container"]
    assert sandbox.writes[-1] == ("container", "rm", "--force", record.container_id)


async def test_wrong_label_never_removes_or_starts(tmp_path):
    binding, executor = scope(tmp_path)
    sandbox = ControlledSandbox(tmp_path, binding, executor, mode="foreign_label")
    with pytest.raises(CustodyError, match="sandbox_identity_or_state_unconfirmed"):
        await sandbox.run("fixed", current=action_current)
    assert sandbox._state() is not None
    assert len(sandbox.writes) == 1 and sandbox.writes[0][0] == "create"
    assert not sandbox._record().events


async def test_revoked_fence_before_start_leaves_no_executed_process(tmp_path):
    binding, executor = scope(tmp_path)
    admission = FixtureAdmission(binding, executor, deny_at=3)
    sandbox = ControlledSandbox(tmp_path, binding, executor, admission=admission)
    with pytest.raises(CustodyError, match="sandbox_lease_not_current"):
        await sandbox.run("fixed", current=action_current)
    assert [args[0] for args in sandbox.writes] == ["create", "container"]
    assert sandbox._state() is None
    assert sandbox._record().last_phase is Phase.REMOVAL_OBSERVED


async def test_action_gate_required_and_rechecked_at_start(tmp_path):
    binding, executor = scope(tmp_path)
    sandbox = ControlledSandbox(tmp_path, binding, executor)
    with pytest.raises(CustodyError, match="sandbox_profile_or_input_denied"):
        await sandbox.run("fixed")
    assert not sandbox.writes and not sandbox.journal.operation_ids()
    calls = 0

    async def revoked_action():
        nonlocal calls
        calls += 1
        return calls < 3

    with pytest.raises(CustodyError, match="sandbox_lease_not_current"):
        await sandbox.run("fixed", current=revoked_action)
    assert calls == 3
    assert [args[0] for args in sandbox.writes] == ["create", "container"]
    assert sandbox._record().last_phase is Phase.REMOVAL_OBSERVED


async def test_role_bound_cli_template_requires_custody_and_action_gate(tmp_path):
    binding, coordinator = scope(tmp_path)
    tool = coordinator.model_copy(update={"id": uuid4()})
    runner = coordinator.model_copy(update={"id": uuid4()})
    root = tmp_path / "journal"
    sessions = async_sessionmaker()
    template = DockerCLIExecutor.create(
        Path(sys.executable).resolve(),
        _DAEMON,
        image_id=_IMAGE,
        entrypoint="main.sh",
        require_custody=True,
    )
    snapshot = GitSnapshot.from_files("a" * 40, {"main.sh": b"printf ok\n"})
    case = CLIAssertion(case_id="benign", stdin="", stdout="ok")
    with pytest.raises(SandboxError, match="case_bound_custody_required"):
        await template.run_case(snapshot.artifact, case, current=action_current)
    scopes = set()
    for actor, phase in (
        (coordinator, MissionState.PLANNING),
        (tool, MissionState.EXECUTING),
        (runner, MissionState.VERIFYING),
    ):
        bound = template.bind_custody(
            root=root,
            sessions=sessions,
            binding=binding,
            executor=actor,
            coordinator=coordinator,
            phase=phase,
        )
        assert bound.custody_matches(
            binding,
            executor=actor,
            coordinator=coordinator,
            phase=phase,
            sessions=sessions,
        )
        assert bound.version == template.version
        assert not bound.custody_matches(
            binding.model_copy(update={"resource_lease_fence": binding.resource_lease_fence + 1})
        )
        assert not bound.custody_matches(binding, executor=binding.principal)
        scopes.add(bound.sandbox._journal._scope)
        with pytest.raises(SandboxError, match="case_action_authority_missing"):
            await bound.run_case(snapshot.artifact, case)
        assert not bound.sandbox._journal.operation_ids()
    assert len(scopes) == 3
    with pytest.raises(CustodyError, match="sandbox_admission_scope_mismatch"):
        template.bind_custody(
            root=root,
            sessions=sessions,
            binding=binding,
            executor=coordinator,
            coordinator=coordinator,
            phase=MissionState.VERIFYING,
        )


async def test_real_benign_custodied_docker_if_explicitly_installed(tmp_path):
    binary, daemon, image = (
        os.getenv("AEO_TEST_DOCKER_EXE"),
        os.getenv("AEO_TEST_DOCKER_DAEMON"),
        os.getenv("AEO_TEST_SANDBOX_IMAGE"),
    )
    if not all((binary, daemon, image)):
        pytest.skip("Explicit local Docker executable/daemon/pinned benign image required")
    binding, executor = scope(tmp_path)
    journal = SandboxJournal(tmp_path / "journal", binding, executor)
    template = DockerCLIExecutor.create(
        Path(binary),
        daemon,
        image_id=image,
        entrypoint="main.sh",
        require_custody=True,
    )
    # Only admission is synthetic here. The Docker CLI and journal are real.
    bound = replace(
        template,
        sandbox=CustodiedDockerSandbox(
            Path(binary),
            daemon,
            template.sandbox._profiles,
            journal=journal,
            admission=FixtureAdmission(binding, executor),
        ),
    )
    artifact = GitSnapshot.from_files("a" * 40, {"main.sh": b"cat\n"})
    assert (
        await bound.run_case(
            artifact.artifact,
            CLIAssertion(case_id="benign", stdin="fixture\n", stdout="fixture\n"),
            current=action_current,
        )
        is CaseStatus.PASSED
    )
    (operation,) = journal.operation_ids()
    record = journal.load(operation)
    assert [event.phase for event in record.events] == list(Phase)
    assert (
        await bound.sandbox.recovery.observe(operation)
    ).state is ObservationState.IDENTIFIED_ABSENT


async def test_concurrent_attempt_and_cancellation_are_fail_closed(tmp_path):
    binding, executor = scope(tmp_path)
    sandbox = ControlledSandbox(tmp_path, binding, executor, mode="block_start")
    first = asyncio.create_task(sandbox.run("fixed", current=action_current))
    try:
        await asyncio.wait_for(sandbox.ready.wait(), timeout=10)
        other = ControlledSandbox(tmp_path, binding, executor)
        with pytest.raises(CustodyError, match="sandbox_previous_operation_unresolved"):
            await other.run("fixed", current=action_current)
        assert not other.writes
    finally:
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
    assert sandbox._state() is None
    assert sandbox._record().last_phase is Phase.REMOVAL_OBSERVED
    assert [args[0] for args in sandbox.writes] == ["create", "start", "container"]


async def test_daemon_replacement_and_corrupt_record_never_authorize_mutation(tmp_path):
    binding, executor = scope(tmp_path)
    sandbox = ControlledSandbox(tmp_path, binding, executor)
    await sandbox.run("fixed", current=action_current)
    record = sandbox._record()
    reopened = ControlledSandbox(tmp_path, binding, executor)
    reopened.daemon_id = "different-engine-98765"
    with pytest.raises(CustodyError, match="sandbox_daemon_changed"):
        await reopened.recovery.observe(record.intent.operation_id)
    with pytest.raises(CustodyError, match="sandbox_daemon_changed"):
        await reopened.run("fixed", current=action_current)
    assert not reopened.writes
    # Local journal tampering is detected through canonical records and hashes.
    marker = next((tmp_path / "journal").rglob("start_requested.json"))
    body = json.loads(marker.read_text())
    body["previous_digest"] = "sha256:" + "f" * 64
    marker.write_text(json.dumps(body, separators=(",", ":")))
    with pytest.raises(CustodyError):
        reopened.journal.load(record.intent.operation_id)
    with pytest.raises(CustodyError):
        await reopened.run("fixed", current=action_current)
    assert not reopened.writes


async def test_incomplete_durable_slot_blocks_create(tmp_path):
    binding, executor = scope(tmp_path)
    sandbox = ControlledSandbox(tmp_path, binding, executor)
    # Crash between the exclusive slot creation and the intent file write.
    (sandbox.journal._scope / "000001").mkdir()
    with pytest.raises(CustodyError, match="sandbox_journal_corrupt"):
        await sandbox.run("fixed", current=action_current)
    assert not sandbox.writes


def fixture_lease(binding, *, state=LeaseState.RECONCILIATION_REQUIRED):
    now = datetime.now(UTC)
    return ResourceLease(
        id=binding.resource_lease_id,
        tenant_id=binding.tenant_id,
        mission_id=binding.mission_id,
        goal_id=binding.goal_id,
        asset_id=binding.asset_id,
        decision_id=uuid4(),
        principal=binding.principal,
        fence=binding.resource_lease_fence,
        row_version=3,
        state=state,
        access=RepoAccess.WRITE,
        authority_epoch=binding.authority_epoch,
        plan_version=binding.plan_version,
        warrant_digest=contract_digest(binding),
        created_at=now - timedelta(minutes=1),
        expires_at=now - timedelta(seconds=1),
        hard_deadline=now + timedelta(minutes=1),
        claimed_at=now - timedelta(minutes=1),
        released_at=None,
    )


class FixtureTransaction:
    def in_transaction(self):
        return True


async def crash_worker(config_path):
    config = json.loads(config_path.read_text())
    runner = ControlledSandbox(
        config_path.parent,
        RuntimeBinding.model_validate(config["binding"]),
        Principal.model_validate(config["executor"]),
        mode=config["mode"],
    )
    await runner.run("fixed", b"benign fixture", current=action_current)


@pytest.mark.parametrize("mode", ["crash_create", "crash_start"])
async def test_actual_worker_process_loss_and_recovery(tmp_path, monkeypatch, mode):
    binding, executor = scope(tmp_path)
    config = tmp_path / "child.json"
    config.write_text(
        json.dumps(
            {
                "binding": binding.model_dump(mode="json"),
                "executor": executor.model_dump(mode="json"),
                "mode": mode,
            }
        )
    )
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        str(Path(__file__).resolve()),
        "--crash-worker",
        str(config),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(15):
            while not (tmp_path / "ready").exists():
                assert child.returncode is None
                await asyncio.sleep(0.05)
    finally:
        # Only the test-owned, benign child is terminated.
        if child.returncode is None:
            child.kill()
        await child.wait()
    assert child.returncode != 0
    observer = ControlledSandbox(tmp_path, binding, executor)
    record = observer._record()
    if mode == "crash_start":
        assert record.last_phase is Phase.START_REQUESTED
        assert record.container_id is not None
    else:
        assert record.last_phase is None
        assert record.container_id is None
    observation = await observer.recovery.observe(record.intent.operation_id)
    assert observation.state is ObservationState.PRESENT
    assert observation.status == ("running" if mode == "crash_start" else "created")
    assert not observer.writes
    assert observer._record() == record  # Read-only recovery did not fabricate an event.

    # This exercises the recovery boundary with explicitly synthetic lease
    # lookup, not a real DB/authorization acceptance or lease-release proof.
    actor = Principal(
        id=uuid4(),
        tenant_id=binding.tenant_id,
        type=PrincipalType.SERVICE_WORKER,
    )
    lease = fixture_lease(binding, state=LeaseState.ACTIVE)

    async def read_lease(session, *, actor, lease_id):
        assert session.in_transaction() and actor.tenant_id == binding.tenant_id
        assert lease_id == binding.resource_lease_id
        return lease

    monkeypatch.setattr("aeo_platform.sandbox_custody.get_resource_lease", read_lease)
    recovery = SandboxRecovery(observer, observer.journal)
    op = record.intent.operation_id
    with pytest.raises(CustodyError, match="sandbox_recovery_lease_mismatch"):
        await recovery.remove_after_lease_reconciliation(
            FixtureTransaction(), actor=actor, operation_id=op
        )
    lease = fixture_lease(binding)
    for forbidden in (executor, binding.principal, actor.model_copy(update={"tenant_id": uuid4()})):
        with pytest.raises(CustodyError, match="sandbox_recovery_scope_denied"):
            await recovery.remove_after_lease_reconciliation(
                FixtureTransaction(),
                actor=forbidden,
                operation_id=op,
            )
    assert not observer.writes
    removed = await recovery.remove_after_lease_reconciliation(
        FixtureTransaction(),
        actor=actor,
        operation_id=op,
    )
    assert removed.state is ObservationState.IDENTIFIED_ABSENT
    assert removed.container_id == observation.container_id
    assert observer.writes == [("container", "rm", "--force", observation.container_id)]
    assert observer._record().last_phase is Phase.REMOVAL_OBSERVED
    # Re-observation never retries a removal that already completed.
    await recovery.remove_after_lease_reconciliation(
        FixtureTransaction(),
        actor=actor,
        operation_id=op,
    )
    assert len(observer.writes) == 1
    assert observer._state() is None


if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "--crash-worker":
    asyncio.run(crash_worker(Path(sys.argv[2])))
