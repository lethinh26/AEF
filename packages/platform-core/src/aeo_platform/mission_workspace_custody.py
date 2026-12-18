"""Trusted local-run candidate custody: canonical Git bytes, S3, and mission ledger.

Only an installed worker coordinator may seal a real MissionWorkspace. This
is a final checkpoint for the first bounded local execution, not a resume
token, delivery authorization, or independent verification result.
"""

import math
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid4, uuid5

from aeo_contracts.budgets import ReservationStatus
from aeo_contracts.governance import (
    ActionKind,
    ActionPermit,
    DataClass,
    DecisionOutcome,
    Environment,
    Principal,
    PrincipalType,
    contract_digest,
    digest_tool_arguments,
)
from aeo_contracts.missions import (
    ArtifactRef,
    CheckpointCommand,
    GateCheck,
    MissionCheckpointSpec,
    MissionOperation,
    MissionState,
    TransitionCommand,
    TrustedGateFacts,
)
from aeo_contracts.runtime import RuntimeBinding
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aeo_platform.authority import (
    check_mission_authority,
    current_policy,
    database_clock,
    lock_authority,
)
from aeo_platform.authority_models import AuthorityPermit
from aeo_platform.budget_models import BudgetReservation
from aeo_platform.git_workspace import (
    MAX_SNAPSHOT_BYTES,
    GitSnapshot,
    changed_paths,
    validate_changes,
)
from aeo_platform.missions import get_mission, record_mission_checkpoint, transition_mission
from aeo_platform.models import ArtifactMetadata, ArtifactUploadReservation, AuditEvent
from aeo_platform.object_store import ArtifactStore
from aeo_platform.portfolio import get_resource_lease, resource_lease_current
from aeo_platform.runtime_authority import PostgresRuntimeAuthority
from aeo_platform.runtime_protocol import sha256_bytes
from aeo_platform.workspace_tools import MissionWorkspace

_MEDIA = "application/x-tar"
_UPLOAD_TTL = timedelta(minutes=5)
_LOCAL_ACTIONS = {ActionKind.READ_CODE, ActionKind.BRANCH_PATCH, ActionKind.RUN_TESTS}
_MAX_OPERATIONS = 512


class CustodyDenied(ValueError):
    """Bounded reason only; never include source bytes, object paths or credentials."""


@dataclass(frozen=True, slots=True, repr=False)
class SealedWorkspace:
    baseline: GitSnapshot
    candidate: GitSnapshot


@dataclass(frozen=True, slots=True)
class _Usage:
    steps: int
    requests: int
    seconds: int
    cost: int
    digest: str


def _key(binding: RuntimeBinding, ref: ArtifactRef) -> str:
    return (
        f"mission-workspaces/{binding.tenant_id}/{binding.mission_id}/"
        f"{binding.run_id}/{ref.id}/{ref.digest[7:]}.tar"
    )


def _ref(binding: RuntimeBinding, kind: str, body: bytes) -> ArtifactRef:
    return ArtifactRef(id=uuid5(binding.run_id, kind), digest=sha256_bytes(body))


async def _current(session, coordinator, binding, states):
    """Both the authenticated coordinator and exact runtime lease must be current."""
    if (
        coordinator.type is not PrincipalType.SERVICE_WORKER
        or coordinator.tenant_id != binding.tenant_id
        or coordinator.id == binding.principal.id
        or binding.resource_lease_id is None
        or binding.resource_lease_fence is None
    ):
        raise CustodyDenied("coordinator_or_lease_missing")
    _, local = await lock_authority(session, binding.tenant_id)
    lease = await get_resource_lease(session, actor=coordinator, lease_id=binding.resource_lease_id)
    if (
        lease.principal != binding.principal
        or lease.mission_id != binding.mission_id
        or lease.goal_id != binding.goal_id
        or lease.asset_id != binding.asset_id
        or lease.authority_epoch != binding.authority_epoch
        or lease.plan_version != binding.plan_version
        or lease.fence != binding.resource_lease_fence
        or not await resource_lease_current(
            session,
            actor=binding.principal,
            mission_id=binding.mission_id,
            lease_id=lease.id,
            fence=lease.fence,
        )
    ):
        raise CustodyDenied("lease_not_current")
    mission = await get_mission(session, tenant_id=binding.tenant_id, mission_id=binding.mission_id)
    if (
        mission is None
        or mission.state not in states
        or mission.warrant is None
        or mission.current_plan_version != binding.plan_version
        or mission.warrant.version != binding.warrant_version
        or mission.warrant.policy_version != binding.policy_version
        or mission.spec.goal_version != binding.goal_version
        or mission.spec.goal_id != binding.goal_id
        or mission.spec.target.asset_id != binding.asset_id
        or mission.warrant.principal != binding.principal
        or (
            mission.started_at is None
            and mission.state not in {MissionState.RESERVING, MissionState.PLANNING}
        )
    ):
        raise CustodyDenied("mission_not_current")
    policy = await current_policy(session, local)
    asset = next((item for item in policy.assets if item.asset_id == binding.asset_id), None)
    if asset is None or asset.data_class not in {DataClass.PUBLIC, DataClass.INTERNAL}:
        raise CustodyDenied("data_class_denied")
    return mission, lease, asset


def _scope(mission, asset, baseline, candidate):
    if (
        baseline.base_commit != mission.spec.target.base_commit
        or candidate.base_commit != baseline.base_commit
    ):
        raise CustodyDenied("base_commit_mismatch")
    validate_changes(
        baseline,
        candidate,
        tuple(
            dict.fromkeys(
                mission.warrant.protected_paths
                + mission.spec.constraints.protected_paths
                + asset.protected_paths
            )
        ),
        min(256, mission.spec.constraints.max_changed_files),
    )


async def _usage(
    session,
    binding,
    executed_permits,
    *,
    baseline_digest,
    candidate_digest,
    verification_hold: UUID | None = None,
):
    """Read real settled ledger and trace; reject unknown or non-local effects."""
    holds = tuple(
        await session.scalars(
            select(BudgetReservation)
            .where(
                BudgetReservation.tenant_id == binding.tenant_id,
                BudgetReservation.mission_id == binding.mission_id,
                BudgetReservation.id != verification_hold
                if verification_hold is not None
                else True,
            )
            .order_by(BudgetReservation.id)
            .limit(_MAX_OPERATIONS + 1)
        )
    )
    permits = tuple(
        await session.scalars(
            select(AuthorityPermit)
            .where(
                AuthorityPermit.tenant_id == binding.tenant_id,
                AuthorityPermit.mission_id == binding.mission_id,
            )
            .order_by(AuthorityPermit.id)
            .limit(_MAX_OPERATIONS + 1)
        )
    )
    traces = tuple(
        await session.scalars(
            select(AuditEvent)
            .where(
                AuditEvent.tenant_id == binding.tenant_id,
                AuditEvent.resource_id == str(binding.mission_id),
                AuditEvent.correlation_id == binding.run_id,
                AuditEvent.action.in_(
                    (
                        "runtime.provider.started",
                        "runtime.provider.settled",
                        "runtime.preparation.started",
                        "runtime.preparation.settled",
                        "runtime.tool.completed",
                        "runtime.tool.uncertain",
                    )
                ),
            )
            .limit(4 * _MAX_OPERATIONS + 1)
        )
    )
    if (
        not holds
        or max(len(holds), len(permits)) > _MAX_OPERATIONS
        or len(traces) > 4 * _MAX_OPERATIONS
        or any(
            row.status not in {ReservationStatus.SETTLED, ReservationStatus.RELEASED}
            or row.goal_id != binding.goal_id
            or row.goal_version != binding.goal_version
            for row in holds
        )
        or any(row.state not in {"settled", "revoked"} for row in permits)
        or any(row.action == "runtime.tool.uncertain" for row in traces)
    ):
        raise CustodyDenied("unreconciled_execution")
    pins = {
        "goal_id": str(binding.goal_id),
        "goal_version": binding.goal_version,
        "asset_id": str(binding.asset_id),
        "plan_version": binding.plan_version,
        "warrant_version": binding.warrant_version,
        "policy_version": binding.policy_version,
        "authority_epoch": binding.authority_epoch,
        "provider_id": binding.provider_id,
        "provider_version": binding.provider_version,
        "profile_digest": binding.profile_digest,
        "resource_lease_id": str(binding.resource_lease_id),
        "resource_lease_fence": binding.resource_lease_fence,
    }
    if any(
        row.actor != f"{binding.principal.type.value}:{binding.principal.id}"
        or row.resource_type != "mission"
        or any(row.details.get(key) != value for key, value in pins.items())
        for row in traces
    ):
        raise CustodyDenied("execution_trace_binding_mismatch")
    settled = {row.id: row for row in holds if row.status == ReservationStatus.SETTLED}
    accounted = set()
    patch_artifacts = set()
    completed = {
        row.details.get("permit_id"): row
        for row in traces
        if row.action == "runtime.tool.completed"
    }
    if (
        {row.id for row in permits if row.state == "settled"} != executed_permits
        or set(completed) != {str(permit_id) for permit_id in executed_permits}
        or len(completed) != sum(row.action == "runtime.tool.completed" for row in traces)
    ):
        raise CustodyDenied("workspace_permit_mismatch")
    for row in permits:
        if row.state == "revoked":
            continue
        permit = ActionPermit.model_validate(row.permit)
        pin = permit.binding
        hold = settled.get(row.budget_reservation_id)
        trace = completed.get(str(row.id))
        if (
            row.digest != contract_digest(permit)
            or row.id != permit.permit_id
            or pin.action_kind not in _LOCAL_ACTIONS
            or pin.environment != Environment.SANDBOX
            or pin.tenant_id != binding.tenant_id
            or pin.mission_id != binding.mission_id
            or pin.goal_id != binding.goal_id
            or pin.goal_version != binding.goal_version
            or pin.asset_id != binding.asset_id
            or pin.principal_id != binding.principal.id
            or pin.plan_version != binding.plan_version
            or pin.warrant_version != binding.warrant_version
            or pin.policy_version != binding.policy_version
            or pin.authority_epoch != binding.authority_epoch
            or hold is None
            or hold.claim_id != row.id
            or row.outcome != "succeeded"
            or row.result_digest is None
            or trace is None
            or trace.reason_code is not None
            or trace.details.get("operation_id") != str(row.operation_id)
            or trace.details.get("decision_id") != str(permit.decision_id)
            or trace.details.get("result_digest") != row.result_digest
        ):
            raise CustodyDenied("unreconciled_tool")
        accounted.add(hold.id)
        if pin.action_kind == ActionKind.BRANCH_PATCH:
            patch_artifacts.add(pin.artifact_digest)
    if candidate_digest != baseline_digest and candidate_digest not in patch_artifacts:
        raise CustodyDenied("candidate_without_patch_permit")
    starts = {
        row.details.get("operation_id"): row
        for row in traces
        if row.action == "runtime.provider.started"
    }
    ends = {
        row.details.get("operation_id"): row
        for row in traces
        if row.action == "runtime.provider.settled"
    }
    prep_starts = [row for row in traces if row.action == "runtime.preparation.started"]
    prep_ends = [row for row in traces if row.action == "runtime.preparation.settled"]
    if len(prep_starts) != len(prep_ends) or len(prep_starts) > 1:
        raise CustodyDenied("unreconciled_preparation")
    for start, end in zip(prep_starts, prep_ends, strict=True):
        operation = uuid5(binding.run_id, "prepare")
        hold = next((row for row in settled.values() if row.operation_id == operation), None)
        if (
            hold is None
            or hold.id in accounted
            or start.details.get("operation_id") != str(operation)
            or end.details.get("operation_id") != str(operation)
            or start.details.get("reservation_id") != str(hold.id)
            or end.details.get("reservation_id") != str(hold.id)
            or str(hold.claim_id) != start.details.get("claim_id")
            or str(hold.claim_id) != end.details.get("claim_id")
            or hold.action_digest != start.details.get("action_digest")
            or hold.evidence_digest != end.details.get("evidence_digest")
            or end.details.get("baseline_digest") != baseline_digest
            or start.outcome != "started"
            or end.outcome != "settled"
            or start.reason_code is not None
            or end.reason_code is not None
        ):
            raise CustodyDenied("unreconciled_preparation")
        accounted.add(hold.id)
    if (
        starts.keys() != ends.keys()
        or None in starts
        or len(starts) + len(ends)
        != sum(row.action.startswith("runtime.provider.") for row in traces)
    ):
        raise CustodyDenied("unreconciled_provider")
    for operation, start in starts.items():
        end = ends[operation]
        hold = settled.get(UUID(start.details["reservation_id"]))
        if (
            hold is None
            or hold.id in accounted
            or str(hold.operation_id) != operation
            or str(hold.claim_id) != start.details.get("claim_id")
            or hold.action_digest != start.details.get("action_digest")
            or start.outcome != "started"
            or start.reason_code is not None
            or end.details.get("reservation_id") != str(hold.id)
            or end.details.get("claim_id") != str(hold.claim_id)
            or end.details.get("request_digest") != start.details.get("request_digest")
            or end.outcome != "settled"
            or end.reason_code is not None
        ):
            raise CustodyDenied("unreconciled_provider")
        accounted.add(hold.id)
    if not settled or accounted != set(settled):
        raise CustodyDenied("unattributed_budget_effect")
    digest = digest_tool_arguments(
        {
            "binding": contract_digest(binding),
            "reservations": [[str(row.id), row.status, row.evidence_digest] for row in holds],
            "permits": [[str(row.id), row.state, row.result_digest] for row in permits],
            "trace_ids": sorted(str(row.id) for row in traces),
        }
    )
    return _Usage(
        sum(row.actual_steps for row in settled.values()),
        len(starts),
        sum(row.actual_seconds for row in settled.values()),
        sum(row.actual_cost_microusd for row in settled.values()),
        digest,
    )


@dataclass(frozen=True, slots=True, repr=False)
class _SealGate:
    """Exact checkpoint + EXECUTING->VERIFYING only; no general gate attestation."""

    coordinator: Principal
    binding: RuntimeBinding
    checkpoint: MissionCheckpointSpec
    usage_digest: str
    executed_permits: frozenset[UUID]
    baseline_digest: str

    async def resolve(self, session, *, context, mission, command):
        if context.actor != self.coordinator or context.mission_id != self.binding.mission_id:
            return None
        current, lease, _ = await _current(
            session, self.coordinator, self.binding, {MissionState.EXECUTING}
        )
        if (
            current != mission
            or (
                await _usage(
                    session,
                    self.binding,
                    self.executed_permits,
                    baseline_digest=self.baseline_digest,
                    candidate_digest=self.checkpoint.artifact_digest,
                )
            ).digest
            != self.usage_digest
        ):
            return None
        if (
            context.operation is MissionOperation.CHECKPOINT
            and isinstance(command, CheckpointCommand)
            and command.checkpoint == self.checkpoint
            and mission.checkpoint is None
        ):
            checks = (GateCheck.ACTOR_AUTHORIZED, GateCheck.CHECKPOINT_VERIFIED)
        elif (
            context.operation is MissionOperation.TRANSITION
            and context.target_state is MissionState.VERIFYING
            and mission.checkpoint is not None
            and mission.checkpoint.checkpoint == self.checkpoint
        ):
            checks = (
                GateCheck.ACTOR_AUTHORIZED,
                GateCheck.CURRENT_AUTHORITY,
                GateCheck.ARTIFACT_OBSERVED,
                GateCheck.EXTERNAL_RECONCILED,
            )
        else:
            return None
        decision = await check_mission_authority(
            session, actor=self.binding.principal, mission_id=self.binding.mission_id
        )
        now = await database_clock(session)
        if decision.outcome is not DecisionOutcome.ALLOW or decision.expires_at is None:
            return None
        return TrustedGateFacts(
            gate_id=uuid4(),
            context_digest=context.digest,
            observed_at=now,
            expires_at=min(decision.expires_at, lease.expires_at, now + timedelta(seconds=20)),
            checks=checks,
            evidence_digest=digest_tool_arguments(
                {"checkpoint": contract_digest(self.checkpoint), "usage": self.usage_digest}
            ),
            policy_decision_id=decision.decision_id,
            warrant=mission.warrant,
            artifact_digest=self.checkpoint.artifact_digest,
        )


@dataclass(frozen=True, slots=True, repr=False)
class WorkspaceCustody:
    sessions: async_sessionmaker[AsyncSession]
    store: ArtifactStore

    async def seal(
        self,
        coordinator: Principal,
        workspace: MissionWorkspace,
        authority: PostgresRuntimeAuthority,
    ):
        binding = workspace.lease.binding
        # Stop further local mutation before uploading. Unknown/failing
        # operations leave the lease occupied for independent reconciliation.
        async with workspace._lock:
            async with self.sessions.begin() as session:
                mission, _, asset = await _current(
                    session, coordinator, binding, {MissionState.EXECUTING}
                )
                access = await authority.check_in_transaction(session, binding)
                if (
                    mission.checkpoint is not None
                    or access.mission != mission
                    or asset.data_class != workspace.lease.data_class
                ):
                    raise CustodyDenied("checkpoint_or_scope_conflict")
                baseline_bytes, candidate_bytes = workspace.freeze()
                baseline, candidate = (
                    GitSnapshot.parse(baseline_bytes),
                    GitSnapshot.parse(candidate_bytes),
                )
                _scope(mission, asset, baseline, candidate)
                executed = frozenset(workspace._executed)
                usage = await _usage(
                    session,
                    binding,
                    executed,
                    baseline_digest=baseline.digest,
                    candidate_digest=candidate.digest,
                )
                revision = mission.row_version
                refs = (
                    _ref(binding, "baseline", baseline_bytes),
                    _ref(binding, "candidate", candidate_bytes),
                )
                keys = tuple(_key(binding, ref) for ref in refs)
                if await session.scalar(
                    select(ArtifactMetadata.id).where(
                        ArtifactMetadata.id.in_(tuple(ref.id for ref in refs))
                    )
                ):
                    raise CustodyDenied("artifact_already_published")
                now = await database_clock(session)
                session.add_all(
                    ArtifactUploadReservation(storage_key=key, expires_at=now + _UPLOAD_TTL)
                    for key in keys
                )
            workspace.close()
        # Existing orphan collector serializes on these same reservation rows.
        async with self.sessions.begin() as session:
            reservations = await self._lock_uploads(session, keys)
            for ref, key, body in zip(refs, keys, (baseline_bytes, candidate_bytes), strict=True):
                await self.store.put_bytes(key, body, content_type=_MEDIA, sha256=ref.digest[7:])
            now = await database_clock(session)
            for row in reservations:
                row.expires_at = now + _UPLOAD_TTL
        async with self.sessions.begin() as session:
            mission, _, asset = await _current(
                session, coordinator, binding, {MissionState.EXECUTING}
            )
            if mission.row_version != revision or mission.checkpoint is not None:
                raise CustodyDenied("checkpoint_revision_changed")
            access = await authority.check_in_transaction(session, binding)
            if access.mission != mission or access.asset_data_class != asset.data_class:
                raise CustodyDenied("checkpoint_or_scope_conflict")
            if (
                await _usage(
                    session,
                    binding,
                    executed,
                    baseline_digest=baseline.digest,
                    candidate_digest=candidate.digest,
                )
            ).digest != usage.digest:
                raise CustodyDenied("execution_changed")
            reservations = await self._lock_uploads(session, keys)
            for ref, key, body in zip(refs, keys, (baseline_bytes, candidate_bytes), strict=True):
                stored = await self.store.get_bytes(key, max_bytes=MAX_SNAPSHOT_BYTES)
                if stored != body or sha256_bytes(stored) != ref.digest:
                    raise CustodyDenied("artifact_readback_mismatch")
                session.add(
                    ArtifactMetadata(
                        id=ref.id,
                        tenant_id=binding.tenant_id,
                        storage_key=key,
                        media_type=_MEDIA,
                        size_bytes=len(body),
                        sha256=ref.digest[7:],
                        classification=asset.data_class.value,
                    )
                )
            now = await database_clock(session)
            seconds = max(usage.seconds, math.ceil((now - mission.started_at).total_seconds()))
            checkpoint = MissionCheckpointSpec(
                plan_version=binding.plan_version,
                warrant_version=binding.warrant_version,
                policy_version=binding.policy_version,
                task_id=binding.run_id,
                step_id=usage.steps,
                base_commit=baseline.base_commit,
                workspace_digest=candidate.digest,
                artifact_digest=candidate.digest,
                artifacts=refs,
                external_effects=(),
                consumed_steps=usage.steps,
                consumed_model_requests=usage.requests,
                consumed_seconds=seconds,
                consumed_cost_microusd=usage.cost,
                changed_files=len(changed_paths(baseline, candidate)),
            )
            limits = mission.spec.resources
            if (
                checkpoint.consumed_steps > limits.max_steps
                or checkpoint.consumed_model_requests > limits.max_model_requests
                or checkpoint.consumed_seconds > limits.max_elapsed_seconds
                or checkpoint.consumed_cost_microusd > limits.max_cost_microusd
            ):
                raise CustodyDenied("checkpoint_budget_exceeded")
            await session.flush()
            gate = _SealGate(
                coordinator, binding, checkpoint, usage.digest, executed, baseline.digest
            )
            recorded = await record_mission_checkpoint(
                session,
                actor=coordinator,
                mission_id=binding.mission_id,
                resolver=gate,
                command=CheckpointCommand(
                    operation_id=uuid5(binding.run_id, "seal-checkpoint"),
                    expected_row_version=revision,
                    checkpoint=checkpoint,
                ),
            )
            transitioned = await transition_mission(
                session,
                actor=coordinator,
                mission_id=binding.mission_id,
                resolver=gate,
                command=TransitionCommand(
                    operation_id=uuid5(binding.run_id, "enter-verifying"),
                    expected_row_version=recorded.mission.row_version,
                    target=MissionState.VERIFYING,
                ),
            )
            for row in reservations:
                await session.delete(row)
            return transitioned.mission

    async def _lock_uploads(self, session, keys):
        rows = tuple(
            await session.scalars(
                select(ArtifactUploadReservation)
                .where(ArtifactUploadReservation.storage_key.in_(keys))
                .order_by(ArtifactUploadReservation.storage_key)
                .with_for_update()
            )
        )
        now = await database_clock(session)
        if {row.storage_key for row in rows} != set(keys) or any(
            row.expires_at <= now for row in rows
        ):
            raise CustodyDenied("upload_reservation_expired")
        return rows

    async def load(self, coordinator: Principal, binding: RuntimeBinding) -> SealedWorkspace:
        """Reload the exact checkpoint from durable bytes, not an agent report."""
        async with self.sessions.begin() as session:
            return await self._load_in_transaction(session, coordinator, binding)

    async def _load_in_transaction(
        self, session, coordinator: Principal, binding: RuntimeBinding
    ) -> SealedWorkspace:
        # The caller owns the tenant/lease transaction when publishing evidence.
        if not session.in_transaction():
            raise CustodyDenied("transaction_required")
        mission, _, asset = await _current(
            session,
            coordinator,
            binding,
            {MissionState.VERIFYING, MissionState.READY_TO_DELIVER},
        )
        checkpoint = mission.checkpoint.checkpoint if mission.checkpoint else None
        if (
            checkpoint is None
            or checkpoint.task_id != binding.run_id
            or checkpoint.has_unknown_effects
            or len(checkpoint.artifacts) < 2
            or checkpoint.artifacts[0].id != uuid5(binding.run_id, "baseline")
            or checkpoint.artifacts[1].id != uuid5(binding.run_id, "candidate")
            or checkpoint.artifact_digest != mission.candidate_artifact_digest
        ):
            raise CustodyDenied("checkpoint_missing")
        snapshots = []
        for ref in checkpoint.artifacts[:2]:
            row = await session.scalar(
                select(ArtifactMetadata).where(
                    ArtifactMetadata.tenant_id == binding.tenant_id,
                    ArtifactMetadata.id == ref.id,
                )
            )
            if (
                row is None
                or row.storage_key != _key(binding, ref)
                or row.media_type != _MEDIA
                or row.sha256 != ref.digest[7:]
                or row.classification != asset.data_class.value
                or not 0 < row.size_bytes <= MAX_SNAPSHOT_BYTES
            ):
                raise CustodyDenied("artifact_metadata_mismatch")
            body = await self.store.get_bytes(row.storage_key, max_bytes=MAX_SNAPSHOT_BYTES)
            if len(body) != row.size_bytes or sha256_bytes(body) != ref.digest:
                raise CustodyDenied("artifact_digest_mismatch")
            snapshots.append(GitSnapshot.parse(body))
        baseline, candidate = snapshots
        if (
            candidate.digest != checkpoint.workspace_digest
            or candidate.digest != checkpoint.artifact_digest
        ):
            raise CustodyDenied("checkpoint_digest_mismatch")
        _scope(mission, asset, baseline, candidate)
        # Do not return bytes after a lease expired during object reads.
        current, _, _ = await _current(session, coordinator, binding, {mission.state})
        if current.row_version != mission.row_version:
            raise CustodyDenied("checkpoint_revision_changed")
        return SealedWorkspace(baseline, candidate)
