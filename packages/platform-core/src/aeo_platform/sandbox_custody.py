"""Durable local sandbox identity, bounded execution, and exact-ID recovery.

This is a trusted host installation, not a model/API tool or a lease-release
resolver. A private local journal is required; no shared database migration.
Docker observations concern only the recorded container on the pinned daemon.
They do not establish worker death, provider credential revocation, or external
effect reconciliation.
"""

import asyncio
import os
import re
import stat
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal, Protocol
from uuid import UUID, uuid4

from aeo_contracts.governance import (
    Digest,
    FrozenContract,
    Principal,
    PrincipalType,
    contract_digest,
    digest_tool_arguments,
)
from aeo_contracts.missions import MissionState
from aeo_contracts.portfolio import LeaseState
from aeo_contracts.runtime import RuntimeBinding
from pydantic import AwareDatetime, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aeo_platform.authority import database_clock
from aeo_platform.mission_workspace_custody import _current
from aeo_platform.portfolio import get_resource_lease
from aeo_platform.runtime_protocol import sha256_bytes
from aeo_platform.sandbox import DockerSandbox, SandboxError, SandboxProfile, SandboxResult
from aeo_platform.test_reports import parse_json_bytes

_MAX_RECORD_BYTES = 16 * 1024
_MAX_OPERATIONS = 512
_ID = re.compile(r"^[a-f0-9]{64}$")
ContainerID = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
ImageID = Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$")]


class CustodyError(SandboxError):
    """Closed reason code, no raw daemon output or source/credential data."""


class ObservationState(StrEnum):
    PRESENT = "present"
    UNKNOWN_CREATE = "unknown_create"
    IDENTIFIED_ABSENT = "identified_absent"


class CustodyIntent(FrozenContract):
    version: Literal["sandbox.custody.v1"] = "sandbox.custody.v1"
    operation_id: UUID
    binding: RuntimeBinding
    executor: Principal
    daemon_digest: Digest
    profile_digest: Digest
    image_id: ImageID
    input_digest: Digest
    created_at: AwareDatetime

    @model_validator(mode="after")
    def exact_scope(self):
        if (
            self.binding.resource_lease_id is None
            or self.binding.resource_lease_fence is None
            or self.executor.type is not PrincipalType.SERVICE_WORKER
            or self.executor.tenant_id != self.binding.tenant_id
            or self.executor.id == self.binding.principal.id
            or self.operation_id.version != 4
        ):
            raise ValueError("sandbox_scope_invalid")
        return self

    @property
    def name(self):
        return "aeo-sandbox-" + self.operation_id.hex

    @property
    def marker(self):
        return contract_digest(self)

    @property
    def labels(self):
        # Unique operation marker binds all other immutable intent metadata.
        return {
            "aeo.sandbox": "true",
            "aeo.custody": self.marker,
            "aeo.operation": str(self.operation_id),
            "aeo.tenant": str(self.binding.tenant_id),
            "aeo.mission": str(self.binding.mission_id),
            "aeo.lease": str(self.binding.resource_lease_id),
            "aeo.fence": str(self.binding.resource_lease_fence),
        }


class DockerObservation(FrozenContract):
    intent_digest: Digest
    daemon_digest: Digest
    state: ObservationState
    observed_at: AwareDatetime
    container_id: ContainerID | None = None
    status: (
        Literal["created", "running", "paused", "restarting", "exited", "dead", "removing"] | None
    ) = None
    running: Annotated[bool, Field(strict=True)] | None = None
    paused: Annotated[bool, Field(strict=True)] | None = None
    restarting: Annotated[bool, Field(strict=True)] | None = None
    pid: Annotated[int, Field(strict=True, ge=0)] | None = None
    exit_code: Annotated[int, Field(strict=True, ge=-255, le=255)] | None = None
    oom_killed: Annotated[bool, Field(strict=True)] | None = None

    @model_validator(mode="after")
    def observation_shape(self):
        details = (
            self.status,
            self.running,
            self.paused,
            self.restarting,
            self.pid,
            self.exit_code,
            self.oom_killed,
        )
        if self.state is ObservationState.PRESENT:
            if self.container_id is None or any(value is None for value in details):
                raise ValueError("container_observation_incomplete")
        elif any(value is not None for value in details) or (
            (self.state is ObservationState.UNKNOWN_CREATE) != (self.container_id is None)
        ):
            raise ValueError("container_absence_invalid")
        return self

    @property
    def exited(self):
        # Container-level observation only. Never a worker/lease stop proof.
        return (
            self.state is ObservationState.PRESENT
            and self.status == "exited"
            and self.running is False
            and self.paused is False
            and self.restarting is False
            and self.pid == 0
        )


class Phase(StrEnum):
    IDENTIFIED = "identified"
    START_REQUESTED = "start_requested"
    EXIT_OBSERVED = "exit_observed"
    REMOVAL_OBSERVED = "removal_observed"


class CustodyEvent(FrozenContract):
    operation_id: UUID
    intent_digest: Digest
    previous_digest: Digest
    phase: Phase
    recorded_at: AwareDatetime
    container_id: ContainerID
    observation: DockerObservation | None = None
    output_digest: Digest | None = None


@dataclass(frozen=True, slots=True)
class CustodyRecord:
    intent: CustodyIntent
    events: tuple[CustodyEvent, ...]

    @property
    def container_id(self):
        return self.events[0].container_id if self.events else None

    @property
    def last_digest(self):
        return contract_digest(self.events[-1]) if self.events else self.intent.marker

    @property
    def last_phase(self):
        return self.events[-1].phase if self.events else None


def _now():
    return datetime.now(UTC)


def _linked(path: Path):
    return path.is_symlink() or path.is_junction()


def validate_journal_root(root: Path) -> Path:
    """Validate an existing private installation directory; never create one."""
    try:
        if (
            not isinstance(root, Path)
            or not root.is_absolute()
            or any(_linked(path) for path in (root, *root.parents))
        ):
            raise ValueError
        root = root.resolve(strict=True)
        if not root.is_dir():
            raise ValueError
        info = root.stat()
        if os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise ValueError
        return root
    except (OSError, ValueError):
        raise CustodyError("sandbox_journal_root_not_private") from None


def _directory_sync(path: Path):
    # POSIX directory entry durability. Windows fsyncs file contents, but the
    # stdlib cannot flush an NTFS directory handle. Process-loss recovery is
    # supported there; sudden power loss of the host is not guaranteed.
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _read_document(path: Path, cls):
    try:
        if _linked(path) or not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError
        with path.open("rb") as stream:
            data = stream.read(_MAX_RECORD_BYTES + 1)
        result = cls.model_validate(parse_json_bytes(data, max_bytes=_MAX_RECORD_BYTES))
        # Canonical typed representation, not mutable raw fields.
        if data != result.model_dump_json().encode("utf-8"):
            raise ValueError
        return result
    except Exception:
        raise CustodyError("sandbox_journal_corrupt") from None


def _append_document(path: Path, document):
    body = document.model_dump_json().encode("utf-8")
    if len(body) > _MAX_RECORD_BYTES:
        raise CustodyError("sandbox_journal_limit")
    try:
        # Exclusive publication: a partial file left by a process crash
        # blocks reuse rather than being overwritten or silently skipped.
        with path.open("xb") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        _directory_sync(path.parent)
    except OSError:
        raise CustodyError("sandbox_journal_write_unconfirmed") from None


class SandboxJournal:
    """Append-only per-operation records in an operator-owned private directory.

    Open the same root and exact binding/executor after process loss. Never
    accept a root or a binding from model input. There is no automatic deletion.
    """

    def __init__(self, root: Path, binding: RuntimeBinding, executor: Principal):
        self.binding = RuntimeBinding.model_validate(binding.model_dump(mode="python"))
        self.executor = Principal.model_validate(executor.model_dump(mode="python"))
        if (
            not root.is_absolute()
            or _linked(root)
            or not root.is_dir()
            or any(_linked(parent) for parent in root.parents)
            or self.binding.resource_lease_id is None
            or self.binding.resource_lease_fence is None
            or self.executor.type is not PrincipalType.SERVICE_WORKER
            or self.executor.tenant_id != self.binding.tenant_id
            or self.executor.id == self.binding.principal.id
        ):
            raise CustodyError("sandbox_journal_scope_invalid")
        self._root = validate_journal_root(root)
        info = self._root.stat()
        if os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise CustodyError("sandbox_journal_root_not_private")
        self._root_identity = (info.st_dev, info.st_ino)
        digest = digest_tool_arguments(
            {
                "kind": "sandbox_journal_scope_v1",
                "binding": contract_digest(self.binding),
                "executor": contract_digest(self.executor),
            }
        )
        self._scope = self._root / ("scope-" + digest[7:])
        try:
            self._scope.mkdir(mode=0o700, exist_ok=True)
            _directory_sync(self._root)
        except OSError:
            raise CustodyError("sandbox_journal_unavailable") from None
        self._check_scope()
        info = self._scope.stat()
        self._scope_identity = (info.st_dev, info.st_ino)

    def _check_scope(self):
        try:
            validate_journal_root(self._root)
            info = self._root.stat()
            if (
                _linked(self._root)
                or not self._root.is_dir()
                or (info.st_dev, info.st_ino) != self._root_identity
                or _linked(self._scope)
                or not self._scope.is_dir()
            ):
                raise ValueError
            scope_info = self._scope.stat()
            if (
                hasattr(self, "_scope_identity")
                and (scope_info.st_dev, scope_info.st_ino) != self._scope_identity
            ):
                raise ValueError
            if os.name != "nt" and (scope_info.st_uid != os.getuid() or scope_info.st_mode & 0o077):
                raise ValueError
        except (OSError, ValueError):
            raise CustodyError("sandbox_journal_scope_unavailable") from None

    def _inventory(self):
        self._check_scope()
        result = []
        try:
            for entry in self._scope.iterdir():
                if len(result) >= _MAX_OPERATIONS:
                    raise ValueError
                if (
                    not re.fullmatch(r"[0-9]{6}", entry.name)
                    or _linked(entry)
                    or not entry.is_dir()
                ):
                    raise ValueError
                result.append(entry)
            result.sort()
            if [entry.name for entry in result] != [
                f"{number:06d}" for number in range(1, len(result) + 1)
            ]:
                raise ValueError
        except (OSError, ValueError):
            raise CustodyError("sandbox_journal_inventory_unavailable") from None
        records = tuple(
            (entry, _read_document(entry / "intent.json", CustodyIntent)) for entry in result
        )
        if any(
            intent.binding != self.binding or intent.executor != self.executor
            for _, intent in records
        ) or len({intent.operation_id for _, intent in records}) != len(records):
            raise CustodyError("sandbox_journal_scope_mismatch")
        return records

    def _find(self, operation_id: UUID):
        if not isinstance(operation_id, UUID) or operation_id.version != 4:
            raise CustodyError("sandbox_operation_invalid")
        for directory, intent in self._inventory():
            if intent.operation_id == operation_id:
                return directory, intent
        raise CustodyError("sandbox_journal_operation_unavailable")

    def operation_ids(self):
        return tuple(intent.operation_id for _, intent in self._inventory())

    def prepare(self, intent: CustodyIntent):
        intent = CustodyIntent.model_validate(intent.model_dump(mode="python"))
        if intent.binding != self.binding or intent.executor != self.executor:
            raise CustodyError("sandbox_journal_scope_mismatch")
        inventory = self._inventory()
        if len(inventory) >= _MAX_OPERATIONS:
            raise CustodyError("sandbox_journal_limit")
        for directory, old_intent in inventory:
            if (
                old_intent.operation_id == intent.operation_id
                or self._load_record(directory, old_intent).last_phase is not Phase.REMOVAL_OBSERVED
            ):
                raise CustodyError("sandbox_previous_operation_unresolved")
            if old_intent.daemon_digest != intent.daemon_digest:
                raise CustodyError("sandbox_daemon_changed")
        # Exclusive sequential slot prevents concurrent new UUIDs from
        # bypassing a live or unresolved operation. An incomplete directory
        # or intent is never overwritten, skipped or reclaimed.
        directory = self._scope / f"{len(inventory) + 1:06d}"
        try:
            directory.mkdir(mode=0o700)
            _directory_sync(self._scope)
        except OSError:
            raise CustodyError("sandbox_intent_already_exists_or_unconfirmed") from None
        _append_document(directory / "intent.json", intent)

    @staticmethod
    def _check_event(record, event):
        phase = event.phase
        allowed = {
            None: {Phase.IDENTIFIED},
            Phase.IDENTIFIED: {Phase.START_REQUESTED, Phase.REMOVAL_OBSERVED},
            Phase.START_REQUESTED: {Phase.EXIT_OBSERVED, Phase.REMOVAL_OBSERVED},
            Phase.EXIT_OBSERVED: {Phase.REMOVAL_OBSERVED},
            Phase.REMOVAL_OBSERVED: set(),
        }
        obs = event.observation
        if (
            phase not in allowed[record.last_phase]
            or event.operation_id != record.intent.operation_id
            or event.intent_digest != record.intent.marker
            or event.previous_digest != record.last_digest
            or (record.container_id is not None and event.container_id != record.container_id)
            or event.recorded_at
            < (record.events[-1].recorded_at if record.events else record.intent.created_at)
            or ((phase is Phase.EXIT_OBSERVED) != (event.output_digest is not None))
            or ((phase is Phase.START_REQUESTED) != (obs is None))
        ):
            raise CustodyError("sandbox_journal_transition_invalid")
        if obs is not None and (
            obs.intent_digest != record.intent.marker
            or obs.daemon_digest != record.intent.daemon_digest
            or obs.container_id != event.container_id
            or not record.intent.created_at <= obs.observed_at <= event.recorded_at
            or (phase is Phase.IDENTIFIED and obs.state is not ObservationState.PRESENT)
            or (phase is Phase.EXIT_OBSERVED and not obs.exited)
            or (
                phase is Phase.REMOVAL_OBSERVED
                and obs.state is not ObservationState.IDENTIFIED_ABSENT
            )
        ):
            raise CustodyError("sandbox_journal_observation_invalid")

    def _load_record(self, directory, intent):
        record = CustodyRecord(intent, ())
        try:
            names = set()
            for entry in directory.iterdir():
                if len(names) >= len(Phase) + 1:
                    raise CustodyError("sandbox_journal_unrecognized_record")
                names.add(entry.name)
        except OSError:
            raise CustodyError("sandbox_journal_unavailable") from None
        if not names <= {"intent.json", *(phase.value + ".json" for phase in Phase)}:
            raise CustodyError("sandbox_journal_unrecognized_record")
        for phase in Phase:
            filename = phase.value + ".json"
            if filename not in names:
                continue
            event = _read_document(directory / filename, CustodyEvent)
            if event.phase is not phase:
                raise CustodyError("sandbox_journal_transition_invalid")
            self._check_event(record, event)
            record = CustodyRecord(intent, (*record.events, event))
        return record

    def load(self, operation_id: UUID):
        return self._load_record(*self._find(operation_id))

    def append(
        self,
        operation_id: UUID,
        phase: Phase,
        *,
        container_id: str,
        observation: DockerObservation | None = None,
        output_digest: str | None = None,
    ):
        directory, intent = self._find(operation_id)
        record = self._load_record(directory, intent)
        event = CustodyEvent(
            operation_id=operation_id,
            intent_digest=record.intent.marker,
            previous_digest=record.last_digest,
            phase=phase,
            recorded_at=_now(),
            container_id=container_id,
            observation=observation,
            output_digest=output_digest,
        )
        self._check_event(record, event)
        _append_document(directory / (phase.value + ".json"), event)
        return event


class SandboxAdmission(Protocol):
    """Installed trusted admission adapter, never a caller/model boolean."""

    binding: RuntimeBinding
    executor: Principal

    async def current(self, seconds: int) -> bool: ...


@dataclass(frozen=True, slots=True, repr=False)
class PostgresSandboxAdmission:
    """Additional live lease fence; existing caller still owns action/budget gate."""

    sessions: async_sessionmaker[AsyncSession]
    binding: RuntimeBinding
    executor: Principal
    coordinator: Principal
    phase: MissionState

    def __post_init__(self):
        if (
            not isinstance(self.phase, MissionState)
            or self.phase
            not in {MissionState.PLANNING, MissionState.EXECUTING, MissionState.VERIFYING}
            or self.executor.type is not PrincipalType.SERVICE_WORKER
            or self.coordinator.type is not PrincipalType.SERVICE_WORKER
            or self.executor.tenant_id != self.binding.tenant_id
            or self.coordinator.tenant_id != self.binding.tenant_id
            or self.binding.resource_lease_id is None
            or self.binding.resource_lease_fence is None
            or self.binding.principal.id in (self.executor.id, self.coordinator.id)
            or (self.phase is MissionState.PLANNING) != (self.executor == self.coordinator)
        ):
            raise CustodyError("sandbox_admission_scope_mismatch")

    async def current(self, seconds: int) -> bool:
        try:
            if type(seconds) is not int or not 0 <= seconds <= 600:
                return False
            async with self.sessions.begin() as session:
                mission, lease, _ = await _current(
                    session,
                    self.coordinator,
                    self.binding,
                    {self.phase},
                )
                now = await database_clock(session)
                deadline = min(lease.expires_at, lease.hard_deadline, mission.warrant.expires_at)
                if mission.started_at is not None:
                    deadline = min(
                        deadline,
                        mission.started_at
                        + timedelta(seconds=mission.spec.resources.max_elapsed_seconds),
                    )
                return (
                    self.executor.type is PrincipalType.SERVICE_WORKER
                    and self.executor.tenant_id == self.binding.tenant_id
                    and self.executor.id != self.binding.principal.id
                    and now + timedelta(seconds=seconds) < deadline
                )
        except Exception:
            return False


class SandboxRecovery:
    """Read only by default. Only exact immutable container identities are used."""

    def __init__(self, sandbox: DockerSandbox, journal: SandboxJournal):
        self._sandbox = sandbox
        self.journal = journal

    async def _command(self, args, *, timeout=5, limit=4096):
        try:
            code, output = await self._sandbox._invoke(args, timeout=timeout, limit=limit)
            if code != 0:
                raise CustodyError("sandbox_daemon_unavailable")
            return output
        except CustodyError:
            raise
        except Exception:
            raise CustodyError("sandbox_daemon_unavailable") from None

    async def daemon_digest(self):
        output = await self._command(["info", "--format", "{{.ID}}"], limit=1024)
        try:
            value = output.strip().decode("ascii")
        except UnicodeError:
            raise CustodyError("sandbox_daemon_identity_unavailable") from None
        if not re.fullmatch(r"[A-Za-z0-9:_-]{8,160}", value):
            raise CustodyError("sandbox_daemon_identity_unavailable")
        # Identity + explicitly configured local endpoint. Never infer that a
        # replacement/reset daemon is the same one from its socket path alone.
        return digest_tool_arguments({"endpoint": self._sandbox._daemon, "id": value})

    async def _same_daemon(self, intent):
        if await self.daemon_digest() != intent.daemon_digest:
            raise CustodyError("sandbox_daemon_changed")

    async def _observe(self, intent: CustodyIntent, container_id: str | None):
        await self._same_daemon(intent)
        filter_arg = f"id={container_id}" if container_id is not None else f"name=^/{intent.name}$"
        output = await self._command(
            [
                "container",
                "ls",
                "--all",
                "--no-trunc",
                "--filter",
                filter_arg,
                "--format",
                "{{.ID}}",
            ]
        )
        try:
            ids = output.decode("ascii").split()
        except UnicodeError:
            raise CustodyError("sandbox_observation_invalid") from None
        if not ids:
            await self._same_daemon(intent)
            return DockerObservation(
                intent_digest=intent.marker,
                daemon_digest=intent.daemon_digest,
                state=(
                    ObservationState.UNKNOWN_CREATE
                    if container_id is None
                    else ObservationState.IDENTIFIED_ABSENT
                ),
                observed_at=_now(),
                container_id=container_id,
            )
        if (
            len(ids) != 1
            or not _ID.fullmatch(ids[0])
            or (container_id is not None and ids[0] != container_id)
        ):
            raise CustodyError("sandbox_identity_conflict")
        identifier = ids[0]
        # Never inspect full Docker configuration (may contain environment
        # or credentials). Select only immutable identity and state fields.
        fields = {
            "id": ".Id",
            "name": ".Name",
            "image": ".Image",
            "status": ".State.Status",
            "running": ".State.Running",
            "paused": ".State.Paused",
            "restarting": ".State.Restarting",
            "pid": ".State.Pid",
            "exit_code": ".State.ExitCode",
            "oom_killed": ".State.OOMKilled",
            "restart_policy": ".HostConfig.RestartPolicy.Name",
            "auto_remove": ".HostConfig.AutoRemove",
        }
        # Docker uses Go templates. Pass the indexed label value as one
        # argument to json, not the index function and its arguments.
        fields.update({key: f'(index .Config.Labels "{key}")' for key in intent.labels})
        template = (
            "{"
            + ",".join(f'"{key}":' + "{{json " + expr + "}}" for key, expr in fields.items())
            + "}"
        )
        raw = await self._command(["container", "inspect", "--format", template, identifier])
        try:
            doc = parse_json_bytes(raw, max_bytes=4096)
            if (
                not isinstance(doc, dict)
                or set(doc) != set(fields)
                or doc["id"] != identifier
                or doc["name"] != "/" + intent.name
                or doc["image"] != intent.image_id
                or doc["restart_policy"] not in {"", "no"}
                or doc["auto_remove"] is not False
                or any(doc[key] != value for key, value in intent.labels.items())
            ):
                raise ValueError
            await self._same_daemon(intent)
            return DockerObservation(
                intent_digest=intent.marker,
                daemon_digest=intent.daemon_digest,
                state=ObservationState.PRESENT,
                observed_at=_now(),
                container_id=identifier,
                **{
                    key: doc[key]
                    for key in (
                        "status",
                        "running",
                        "paused",
                        "restarting",
                        "pid",
                        "exit_code",
                        "oom_killed",
                    )
                },
            )
        except CustodyError:
            raise
        except Exception:
            raise CustodyError("sandbox_identity_or_state_unconfirmed") from None

    async def observe(self, operation_id: UUID):
        """Read the journal and actual daemon, never mutate or invent stop proof.

        A name miss before full identity was pinned remains UNKNOWN_CREATE,
        including when the original CLI died before its create response.
        """
        record = self.journal.load(operation_id)
        return await self._observe(record.intent, record.container_id)

    async def _remove_identified(self, record: CustodyRecord):
        identifier = record.container_id
        if identifier is None:
            raise CustodyError("sandbox_cleanup_identity_unconfirmed")
        observed = await self._observe(record.intent, identifier)
        if (
            record.last_phase is Phase.REMOVAL_OBSERVED
            and observed.state is not ObservationState.IDENTIFIED_ABSENT
        ):
            raise CustodyError("sandbox_removed_identity_reappeared")
        if observed.state is ObservationState.PRESENT:
            await self._same_daemon(record.intent)
            try:
                # No arbitrary names, labels-as-selection, prune, or broad
                # cleanup. Even after an ambiguous reply, only read afterwards.
                await self._command(["container", "rm", "--force", identifier], timeout=10)
            except CustodyError:
                pass
            observed = await self._observe(record.intent, identifier)
        if observed.state is not ObservationState.IDENTIFIED_ABSENT:
            raise CustodyError("sandbox_cleanup_unconfirmed")
        return observed

    async def remove_after_lease_reconciliation(
        self, session: AsyncSession, *, actor: Principal, operation_id: UUID
    ):
        """Independent configured scheduler can remove only an exact pinned ID.

        Requires a caller-owned PostgreSQL transaction with the live lease in
        RECONCILIATION_REQUIRED. No release of slot, permit or budget. This
        method may pin a newly observed exact marker/ID following a lost
        create response. An absent name without a known ID stays unresolved.
        """
        record = self.journal.load(operation_id)
        binding = record.intent.binding
        if (
            not session.in_transaction()
            or actor.tenant_id != binding.tenant_id
            or actor.id in {binding.principal.id, record.intent.executor.id}
            or actor.type not in {PrincipalType.SERVICE_WORKER, PrincipalType.HUMAN_USER}
        ):
            raise CustodyError("sandbox_recovery_scope_denied")
        lease = await get_resource_lease(session, actor=actor, lease_id=binding.resource_lease_id)
        if (
            lease.state is not LeaseState.RECONCILIATION_REQUIRED
            or lease.tenant_id != binding.tenant_id
            or lease.id != binding.resource_lease_id
            or lease.fence != binding.resource_lease_fence
            or lease.principal != binding.principal
            or lease.mission_id != binding.mission_id
            or lease.goal_id != binding.goal_id
            or lease.asset_id != binding.asset_id
            or lease.plan_version != binding.plan_version
            or lease.authority_epoch != binding.authority_epoch
        ):
            raise CustodyError("sandbox_recovery_lease_mismatch")
        async with asyncio.timeout(30):
            if record.container_id is None:
                found = await self._observe(record.intent, None)
                if found.state is not ObservationState.PRESENT:
                    raise CustodyError("sandbox_create_unconfirmed")
                self.journal.append(
                    operation_id,
                    Phase.IDENTIFIED,
                    container_id=found.container_id,
                    observation=found,
                )
                record = self.journal.load(operation_id)
            observation = await self._remove_identified(record)
            latest = self.journal.load(operation_id)
            if latest.last_phase is not Phase.REMOVAL_OBSERVED:
                self.journal.append(
                    operation_id,
                    Phase.REMOVAL_OBSERVED,
                    container_id=record.container_id,
                    observation=observation,
                )
            return observation


class CustodiedDockerSandbox(DockerSandbox):
    """Drop-in installed DockerSandbox subtype with durable one-use custody.

    Use only with an authenticated lease-bound worker. The existing
    DockerCLIExecutor supplies the action-specific budget/current checks.
    This class adds the exact live lease guard before create and start.
    """

    def __init__(
        self,
        docker_executable: Path,
        daemon: str,
        profiles: Mapping[str, SandboxProfile],
        *,
        journal: SandboxJournal,
        admission: SandboxAdmission,
    ):
        super().__init__(docker_executable, daemon, profiles)
        if admission.binding != journal.binding or admission.executor != journal.executor:
            raise CustodyError("sandbox_admission_scope_mismatch")
        self._journal = journal
        self._admission = admission
        self.recovery = SandboxRecovery(self, journal)

    async def _admit(self, seconds: int, current: Callable[[], Awaitable[bool]]):
        if await self._admission.current(seconds) is not True or await current() is not True:
            raise CustodyError("sandbox_lease_not_current")

    async def _cleanup_owned(self, intent):
        async with asyncio.timeout(30):
            await self._cleanup_owned_bounded(intent)

    async def _cleanup_owned_bounded(self, intent):
        record = self._journal.load(intent.operation_id)
        if record.container_id is None:
            # A create can commit before its response. Resolve the exact
            # unique name AND full immutable marker before any removal.
            observation = await self.recovery.observe(intent.operation_id)
            if observation.state is not ObservationState.PRESENT:
                raise CustodyError("sandbox_create_unconfirmed")
            self._journal.append(
                intent.operation_id,
                Phase.IDENTIFIED,
                container_id=observation.container_id,
                observation=observation,
            )
            record = self._journal.load(intent.operation_id)
        observation = await self.recovery._remove_identified(record)
        if self._journal.load(intent.operation_id).last_phase is not Phase.REMOVAL_OBSERVED:
            self._journal.append(
                intent.operation_id,
                Phase.REMOVAL_OBSERVED,
                container_id=record.container_id,
                observation=observation,
            )

    async def run(
        self,
        profile_id: str,
        data: bytes = b"",
        *,
        current: Callable[[], Awaitable[bool]] | None = None,
    ) -> SandboxResult:
        if (
            profile_id not in self._profiles
            or type(data) is not bytes
            or len(data) > 4 * 1024 * 1024
            or not callable(current)
        ):
            raise CustodyError("sandbox_profile_or_input_denied")
        profile = self._profiles[profile_id]
        await self._admit(profile.timeout_seconds, current)
        daemon = await self.recovery.daemon_digest()
        code, volumes = await self._invoke(
            ["image", "inspect", "--format", "{{json .Config.Volumes}}", profile.image_id],
            timeout=5,
            limit=4096,
        )
        if code != 0 or volumes.strip() not in {b"null", b"{}"}:
            raise CustodyError("sandbox_image_not_approved")
        intent = CustodyIntent(
            operation_id=uuid4(),
            binding=self._journal.binding,
            executor=self._journal.executor,
            daemon_digest=daemon,
            profile_digest=digest_tool_arguments(profile.model_dump(mode="json")),
            image_id=profile.image_id,
            input_digest=sha256_bytes(data),
            created_at=_now(),
        )
        # Durable boundary before Docker can create any external object.
        self._journal.prepare(intent)
        dispatched = False
        try:
            await self.recovery._same_daemon(intent)
            args = self._create_args(intent.name, profile)
            labels = []
            for key, value in intent.labels.items():
                if key != "aeo.sandbox":  # Existing fixed sandbox label.
                    labels.extend(("--label", f"{key}={value}"))
            args[1:1] = labels
            await self._admit(profile.timeout_seconds, current)
            dispatched = True
            code, output = await self._invoke(args, timeout=30, limit=4096)
            # Require the exact Docker-returned ID AND independent inspection.
            try:
                identifier = output.strip().decode("ascii") if code == 0 else ""
            except UnicodeError:
                raise CustodyError("sandbox_create_unconfirmed") from None
            if not _ID.fullmatch(identifier):
                raise CustodyError("sandbox_create_unconfirmed")
            observed = await self.recovery._observe(intent, identifier)
            if (
                observed.state is not ObservationState.PRESENT
                or observed.status != "created"
                or observed.pid != 0
                or observed.running
                or observed.paused
                or observed.restarting
            ):
                raise CustodyError("sandbox_create_identity_unconfirmed")
            self._journal.append(
                intent.operation_id,
                Phase.IDENTIFIED,
                container_id=identifier,
                observation=observed,
            )
            await self.recovery._same_daemon(intent)
            # Start can be ambiguous independently of create.
            self._journal.append(
                intent.operation_id,
                Phase.START_REQUESTED,
                container_id=identifier,
            )
            await self._admit(profile.timeout_seconds, current)
            code, output = await self._invoke(
                ["start", "--attach", "--interactive", identifier],
                timeout=profile.timeout_seconds,
                limit=profile.max_output_bytes,
                data=data,
            )
            observed = await self.recovery._observe(intent, identifier)
            if (
                not observed.exited
                or observed.exit_code != code
                or observed.oom_killed is not False
            ):
                raise CustodyError("sandbox_result_unconfirmed")
            digest = sha256_bytes(output)
            self._journal.append(
                intent.operation_id,
                Phase.EXIT_OBSERVED,
                container_id=identifier,
                observation=observed,
                output_digest=digest,
            )
            await self._admit(0, current)
            return SandboxResult(code, output, digest, profile.image_id)
        finally:
            if dispatched:
                # The journal survives a hard process kill. In ordinary
                # cancellation attempt bounded exact-ID cleanup, preserving
                # incomplete intent on failure. Never return unconfirmed output.
                task = asyncio.create_task(self._cleanup_owned(intent))
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    await task
                    raise
