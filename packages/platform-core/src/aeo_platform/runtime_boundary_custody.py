"""Durable private native step boundaries using existing PG/S3 custody.

Publication is a read-back checked artifact plus a deterministic digest-only
barrier, not an execution grant. A missing barrier or any unmatched later
operation refuses recovery. No expired lease takeover or replay is provided.
"""

import base64
import re
from dataclasses import dataclass
from typing import Literal
from uuid import UUID, uuid5

from aeo_contracts.governance import (
    ActionKind,
    Digest,
    Principal,
    contract_digest,
    digest_tool_arguments,
)
from aeo_contracts.missions import MissionState
from aeo_contracts.runtime import MAX_TOOL_RESULT_BYTES, RuntimeBinding, RuntimeTask
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import or_, select

from aeo_platform.authority import database_clock
from aeo_platform.git_workspace import MAX_SNAPSHOT_BYTES, GitSnapshot
from aeo_platform.mission_workspace_custody import (
    _UPLOAD_TTL,
    CustodyDenied,
    WorkspaceCustody,
    _current,
    _scope,
    _usage,
)
from aeo_platform.models import ArtifactMetadata, ArtifactUploadReservation, AuditEvent
from aeo_platform.runtime_authority import PostgresRuntimeAuthority, RuntimeAccess
from aeo_platform.runtime_boundaries import (
    MAX_TRANSCRIPT_BYTES,
    BoundaryPhase,
    RuntimeBoundary,
    task_digest,
)
from aeo_platform.runtime_protocol import (
    SYSTEM,
    encode_document,
    native_document,
    native_exchange_messages,
    parse_document,
    sha256_bytes,
)
from aeo_platform.runtime_tools import RuntimeToolRegistry
from aeo_platform.workspace_tools import MissionWorkspace

BOUNDARY_MEDIA_TYPE = "application/vnd.aeo.runtime-boundary+json"
_ACTION = "runtime.boundary.committed"
_MAX_ARCHIVE_TEXT = 4 * ((MAX_SNAPSHOT_BYTES + 2) // 3)
_MAX_BODY = _MAX_ARCHIVE_TEXT + MAX_TRANSCRIPT_BYTES + 32768
_MAX_RUN_BYTES = 64 * 1024 * 1024
_DIGEST = re.compile(r"sha256:[a-f0-9]{64}")


class _BoundaryArtifact(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    version: Literal[1] = 1
    binding_digest: Digest
    grant_digest: Digest
    previous_digest: Digest | None
    baseline_digest: Digest
    candidate_digest: Digest
    usage_digest: Digest
    executed_permit_ids: tuple[UUID, ...] = Field(max_length=128)
    boundary: RuntimeBoundary = Field(repr=False)
    archive: str = Field(max_length=_MAX_ARCHIVE_TEXT, repr=False)


@dataclass(frozen=True, slots=True, repr=False)
class LoadedBoundary:
    boundary: RuntimeBoundary
    candidate: GitSnapshot
    executed_permit_ids: frozenset[UUID]
    artifact_digest: str


def _artifact_id(binding, step):
    return uuid5(binding.run_id, f"runtime-boundary:{step}")


def _key(binding, step, digest):
    return (
        f"mission-workspaces/{binding.tenant_id}/{binding.mission_id}/{binding.run_id}/"
        f"runtime-boundaries/{step}/{digest[7:]}.json"
    )


def _details(binding, material, digest):
    return {
        "step": material.boundary.steps,
        "requests": material.boundary.requests,
        "phase": material.boundary.phase.value,
        "binding_digest": material.binding_digest,
        "grant_digest": material.grant_digest,
        "previous_digest": material.previous_digest,
        "artifact_id": str(_artifact_id(binding, material.boundary.steps)),
        "artifact_digest": digest,
        "usage_digest": material.usage_digest,
    }


async def _chain(session, binding, coordinator, classification, grant_digest):
    rows = tuple(
        await session.scalars(
            select(AuditEvent)
            .where(
                AuditEvent.tenant_id == binding.tenant_id,
                AuditEvent.correlation_id == binding.run_id,
                AuditEvent.action == _ACTION,
            )
            .limit(130)
        )
    )
    if len(rows) > 129 or any(type(row.details.get("step")) is not int for row in rows):
        raise CustodyDenied("boundary_chain_invalid")
    rows = tuple(sorted(rows, key=lambda row: row.details["step"]))
    metadata = {
        row.id: row
        for row in await session.scalars(
            select(ArtifactMetadata).where(
                ArtifactMetadata.tenant_id == binding.tenant_id,
                ArtifactMetadata.id.in_([_artifact_id(binding, i) for i in range(len(rows))]),
            )
        )
    }
    previous = None
    for step, row in enumerate(rows):
        details = row.details
        artifact_id = _artifact_id(binding, step)
        artifact = metadata.get(artifact_id)
        digest = details.get("artifact_digest")
        phase = details.get("phase")
        if (
            set(details)
            != {
                "step",
                "requests",
                "phase",
                "binding_digest",
                "grant_digest",
                "previous_digest",
                "artifact_id",
                "artifact_digest",
                "usage_digest",
            }
            or row.id != uuid5(artifact_id, "committed")
            or row.actor != f"{coordinator.type.value}:{coordinator.id}"
            or row.resource_type != "mission"
            or row.resource_id != str(binding.mission_id)
            or row.outcome != "committed"
            or row.reason_code is not None
            or details["step"] != step
            or type(details["requests"]) is not int
            or details["requests"] != (step + 1) // 2
            or phase
            not in (
                {BoundaryPhase.PROVIDER_READY.value}
                if step % 2 == 0
                else {BoundaryPhase.TOOL_READY.value, BoundaryPhase.CANDIDATE_READY.value}
            )
            or (phase == BoundaryPhase.CANDIDATE_READY.value and step != len(rows) - 1)
            or details["binding_digest"] != contract_digest(binding)
            or details["grant_digest"] != grant_digest
            or details["previous_digest"] != previous
            or details["artifact_id"] != str(artifact_id)
            or not isinstance(digest, str)
            or not _DIGEST.fullmatch(digest)
            or not isinstance(details["usage_digest"], str)
            or not _DIGEST.fullmatch(details["usage_digest"])
            or artifact is None
            or artifact.storage_key != _key(binding, step, digest)
            or artifact.media_type != BOUNDARY_MEDIA_TYPE
            or artifact.sha256 != digest[7:]
            or artifact.classification != classification
            or not 0 < artifact.size_bytes <= _MAX_BODY
        ):
            raise CustodyDenied("boundary_chain_invalid")
        previous = digest
    total_bytes = sum(artifact.size_bytes for artifact in metadata.values())
    if total_bytes > _MAX_RUN_BYTES:
        raise CustodyDenied("boundary_run_storage_limit")
    return rows, total_bytes


@dataclass(frozen=True, slots=True, repr=False)
class RuntimeBoundaryCustody:
    custody: WorkspaceCustody
    coordinator: Principal
    authority: PostgresRuntimeAuthority
    workspace: MissionWorkspace
    registry: RuntimeToolRegistry
    task: RuntimeTask

    async def _live(self, session, binding, boundary=None):
        if binding != self.workspace.lease.binding:
            raise CustodyDenied("boundary_binding_mismatch")
        mission, _, asset = await _current(
            session, self.coordinator, binding, {MissionState.EXECUTING}
        )
        access = await self.authority.check_in_transaction(session, binding)
        if (
            mission.checkpoint is not None
            or access.mission != mission
            or asset.data_class != self.workspace.lease.data_class
            or self.task.data_class != asset.data_class
        ):
            raise CustodyDenied("boundary_scope_mismatch")
        if boundary is not None and (
            boundary.task_digest != task_digest(self.task)
            or boundary.schema_digest
            != sha256_bytes(encode_document(self.registry.schemas(access)))
        ):
            raise CustodyDenied("boundary_context_mismatch")
        return access, asset

    async def _receipts(self, session, binding, access, asset, boundary, candidate, executed):
        baseline = self.workspace.baseline
        _scope(access.mission, asset, baseline, candidate)
        usage = await _usage(
            session,
            binding,
            executed,
            baseline_digest=baseline.digest,
            candidate_digest=candidate.digest,
        )
        # Preparation consumes exactly one step in this installed slice. The
        # native counter is separate; never treat the ledger's prep as a turn.
        if usage.requests != boundary.requests or usage.steps != boundary.steps + 1:
            raise CustodyDenied("boundary_usage_mismatch")
        traces = tuple(
            await session.scalars(
                select(AuditEvent)
                .where(
                    AuditEvent.tenant_id == binding.tenant_id,
                    AuditEvent.correlation_id == binding.run_id,
                    or_(
                        AuditEvent.action == "runtime.provider.settled",
                        AuditEvent.action.like("runtime.tool.%"),
                    ),
                )
                .limit(513)
            )
        )
        by_id = {row.id: row for row in traces}
        expected = set()
        messages = [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": self.task.context},
        ]
        schemas = self.registry.schemas(access)
        for turn, digest in enumerate(boundary.provider_completions, 1):
            operation = uuid5(binding.run_id, f"provider:{turn}")
            event_id = uuid5(operation, "settled")
            row = by_id.get(event_id)
            expected.add(event_id)
            if (
                row is None
                or row.action != "runtime.provider.settled"
                or row.details.get("turn") != turn
                or row.details.get("operation_id") != str(operation)
                or row.details.get("completion_digest") != digest
                or row.details.get("request_digest")
                != sha256_bytes(
                    encode_document(
                        native_document(
                            access.provider.profile.model,
                            messages,
                            access.provider.grant.max_output_tokens,
                            schemas,
                        )
                    )
                )
                or row.details.get("http_status") != 200
                or row.outcome != "settled"
                or row.reason_code is not None
            ):
                raise CustodyDenied("boundary_provider_receipt_mismatch")
            if turn <= len(boundary.history):
                exchange = boundary.history[turn - 1]
                messages.extend(native_exchange_messages(exchange.call, exchange.result))
        permits = set()
        tools = {tool.name: tool for tool in self.registry.available(access)}
        if boundary.pending is not None:
            pending_tool = tools.get(boundary.pending.name)
            if pending_tool is None:
                raise CustodyDenied("boundary_tool_missing")
            pending_tool.argument_model.model_validate(boundary.pending.arguments, strict=True)
        workspace_digest = baseline.digest
        for exchange in boundary.history:
            call = exchange.call
            tool = tools.get(call.name)
            if tool is None:
                raise CustodyDenied("boundary_tool_missing")
            normalized = tool.argument_model.model_validate(call.arguments, strict=True).model_dump(
                mode="json"
            )
            output = parse_document(exchange.result.content.encode("utf-8"), MAX_TOOL_RESULT_BYTES)
            next_digest = output.get("workspace_digest")
            if (
                normalized.get("workspace_digest") != workspace_digest
                or normalized.get("base_commit") != baseline.base_commit
                or not isinstance(next_digest, str)
                or not _DIGEST.fullmatch(next_digest)
                or (next_digest != workspace_digest) != (tool.kind is ActionKind.BRANCH_PATCH)
                or exchange.result.data_class != asset.data_class
            ):
                raise CustodyDenied("boundary_workspace_lineage_mismatch")
            workspace_digest = next_digest
            args_digest = digest_tool_arguments(normalized)
            call_digest = sha256_bytes(call.call_id.encode("ascii"))
            operation = uuid5(binding.run_id, "tool:" + call_digest)
            permit_id = None
            for phase in ("proposed", "claimed", "completed"):
                event_id = uuid5(operation, phase)
                row = by_id.get(event_id)
                expected.add(event_id)
                if (
                    row is None
                    or row.action != f"runtime.tool.{phase}"
                    or row.outcome != phase
                    or row.reason_code is not None
                    or row.details.get("operation_id") != str(operation)
                    or row.details.get("call_id_digest") != call_digest
                    or row.details.get("arguments_digest") != args_digest
                ):
                    raise CustodyDenied("boundary_tool_receipt_mismatch")
                if phase == "claimed":
                    permit_id = UUID(row.details["permit_id"])
                elif phase == "completed":
                    if row.details.get("permit_id") != str(permit_id) or row.details.get(
                        "result_digest"
                    ) != sha256_bytes(encode_document(exchange.result.model_dump(mode="json"))):
                        raise CustodyDenied("boundary_tool_result_mismatch")
                    permits.add(permit_id)
        if (
            permits != executed
            or workspace_digest != candidate.digest
            or set(by_id) != expected
            or any(
                row.actor != f"{binding.principal.type.value}:{binding.principal.id}"
                or row.resource_type != "mission"
                or row.resource_id != str(binding.mission_id)
                for row in traces
            )
        ):
            raise CustodyDenied("boundary_operation_suffix")
        return usage.digest

    async def record(
        self, binding: RuntimeBinding, access: RuntimeAccess, boundary: RuntimeBoundary
    ):
        boundary = RuntimeBoundary.model_validate(boundary.model_dump(mode="python"))
        step = boundary.steps
        artifact_id = _artifact_id(binding, step)
        async with self.workspace._lock:
            async with self.custody.sessions.begin() as session:
                current, asset = await self._live(session, binding, boundary)
                if current.grant_digest != access.grant_digest:
                    raise CustodyDenied("boundary_grant_changed")
                _, archive = self.workspace.freeze()
                candidate = GitSnapshot.parse(archive)
                executed = frozenset(self.workspace._executed)
                usage_digest = await self._receipts(
                    session, binding, current, asset, boundary, candidate, executed
                )
                rows, prior_bytes = await _chain(
                    session, binding, self.coordinator, asset.data_class.value, current.grant_digest
                )
                if len(rows) != step or (
                    rows and rows[-1].details["phase"] == BoundaryPhase.CANDIDATE_READY.value
                ):
                    raise CustodyDenied("boundary_step_already_recorded_or_missing")
                material = _BoundaryArtifact(
                    binding_digest=contract_digest(binding),
                    grant_digest=current.grant_digest,
                    previous_digest=rows[-1].details["artifact_digest"] if rows else None,
                    baseline_digest=self.workspace.baseline.digest,
                    candidate_digest=candidate.digest,
                    usage_digest=usage_digest,
                    executed_permit_ids=tuple(sorted(executed)),
                    boundary=boundary,
                    archive=base64.b64encode(archive).decode("ascii"),
                )
                body = encode_document(material.model_dump(mode="json"))
                if (
                    len(body) > _MAX_BODY
                    or prior_bytes + len(body) > _MAX_RUN_BYTES
                    or await session.get(ArtifactMetadata, artifact_id) is not None
                ):
                    raise CustodyDenied("boundary_artifact_limit_or_conflict")
                digest = sha256_bytes(body)
                key = _key(binding, step, digest)
                now = await database_clock(session)
                session.add(
                    ArtifactUploadReservation(storage_key=key, expires_at=now + _UPLOAD_TTL)
                )
            async with self.custody.sessions.begin() as session:
                reservations = await self.custody._lock_uploads(session, (key,))
                await self.custody.store.put_bytes(
                    key, body, content_type=BOUNDARY_MEDIA_TYPE, sha256=digest[7:]
                )
                reservations[0].expires_at = await database_clock(session) + _UPLOAD_TTL
            async with self.custody.sessions.begin() as session:
                current, asset = await self._live(session, binding, boundary)
                rows, prior_bytes = await _chain(
                    session, binding, self.coordinator, asset.data_class.value, current.grant_digest
                )
                if (
                    current.grant_digest != material.grant_digest
                    or len(rows) != step
                    or prior_bytes + len(body) > _MAX_RUN_BYTES
                    or (rows[-1].details["artifact_digest"] if rows else None)
                    != material.previous_digest
                    or await self._receipts(
                        session, binding, current, asset, boundary, candidate, executed
                    )
                    != usage_digest
                ):
                    raise CustodyDenied("boundary_state_changed")
                reservations = await self.custody._lock_uploads(session, (key,))
                if await self.custody.store.get_bytes(key, max_bytes=_MAX_BODY) != body:
                    raise CustodyDenied("boundary_readback_mismatch")
                await self._live(session, binding, boundary)
                session.add(
                    ArtifactMetadata(
                        id=artifact_id,
                        tenant_id=binding.tenant_id,
                        storage_key=key,
                        media_type=BOUNDARY_MEDIA_TYPE,
                        size_bytes=len(body),
                        sha256=digest[7:],
                        classification=asset.data_class.value,
                    )
                )
                session.add(
                    AuditEvent(
                        id=uuid5(artifact_id, "committed"),
                        tenant_id=binding.tenant_id,
                        actor=f"{self.coordinator.type.value}:{self.coordinator.id}",
                        action=_ACTION,
                        resource_type="mission",
                        resource_id=str(binding.mission_id),
                        outcome="committed",
                        correlation_id=binding.run_id,
                        details=_details(binding, material, digest),
                    )
                )
                await session.delete(reservations[0])

    async def restore_workspace(self, binding: RuntimeBinding) -> RuntimeBoundary:
        """Populate an unused workspace only after validating the full durable chain."""
        async with self.workspace._lock:
            if self.workspace._executed or self.workspace.digest != self.workspace.baseline.digest:
                raise CustodyDenied("boundary_workspace_not_fresh")
            loaded = await self.load_latest(binding)
            self.workspace.check()
            self.workspace._candidate = loaded.candidate
            self.workspace._executed.update(loaded.executed_permit_ids)
            return loaded.boundary

    async def reload_live(self, binding: RuntimeBinding) -> RuntimeBoundary:
        """A surviving supervisor must still own the exact committed workspace."""
        async with self.workspace._lock:
            loaded = await self.load_latest(binding)
            if (
                loaded.candidate.digest != self.workspace.digest
                or loaded.executed_permit_ids != self.workspace._executed
            ):
                raise CustodyDenied("boundary_live_workspace_mismatch")
            return loaded.boundary

    async def load_latest(self, binding: RuntimeBinding) -> LoadedBoundary:
        """Read only under the original live lease; never dispatch or rebind.

        The caller supplies the pinned baseline and original task/registry via a
        freshly constructed workspace. Its ephemeral candidate is not consulted.
        """
        async with self.custody.sessions.begin() as session:
            access, asset = await self._live(session, binding)
            rows, _ = await _chain(
                session, binding, self.coordinator, asset.data_class.value, access.grant_digest
            )
            if not rows:
                raise CustodyDenied("boundary_missing")
            anchor = rows[-1].details
            digest = anchor["artifact_digest"]
            artifact = await session.get(ArtifactMetadata, UUID(anchor["artifact_id"]))
            body = await self.custody.store.get_bytes(artifact.storage_key, max_bytes=_MAX_BODY)
            if len(body) != artifact.size_bytes or sha256_bytes(body) != digest:
                raise CustodyDenied("boundary_digest_mismatch")
            try:
                material = _BoundaryArtifact.model_validate_json(body)
                candidate = GitSnapshot.parse(base64.b64decode(material.archive, validate=True))
            except Exception:
                raise CustodyDenied("boundary_payload_invalid") from None
            executed = frozenset(material.executed_permit_ids)
            if (
                encode_document(material.model_dump(mode="json")) != body
                or _details(binding, material, digest) != anchor
                or material.binding_digest != contract_digest(binding)
                or material.grant_digest != access.grant_digest
                or material.baseline_digest != self.workspace.baseline.digest
                or material.candidate_digest != candidate.digest
                or tuple(sorted(executed)) != material.executed_permit_ids
            ):
                raise CustodyDenied("boundary_payload_mismatch")
            access, asset = await self._live(session, binding, material.boundary)
            if (
                await self._receipts(
                    session, binding, access, asset, material.boundary, candidate, executed
                )
                != material.usage_digest
            ):
                raise CustodyDenied("boundary_receipts_changed")
            await self._live(session, binding, material.boundary)
            return LoadedBoundary(material.boundary, candidate, executed, digest)
