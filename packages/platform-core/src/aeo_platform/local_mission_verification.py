"""Budgeted independent Docker verification of a sealed local candidate.

Installed service boundary only: the executor cannot submit a report, runner,
oracle, success flag or lifecycle gate. The exact preparation pins, checkpoint
and lease are rechecked before publication. Baseline is replayed from the
immutable input (not a prospective pre-execution observation).
"""

import asyncio
import json
import math
import time
from dataclasses import dataclass
from datetime import timedelta
from uuid import uuid4, uuid5

from aeo_contracts.budgets import (
    BudgetSettlement,
    BudgetUnits,
    ReservationRequest,
    ReservationStatus,
)
from aeo_contracts.governance import (
    DecisionOutcome,
    Principal,
    PrincipalType,
    contract_digest,
    digest_tool_arguments,
)
from aeo_contracts.missions import (
    AcceptanceKind,
    ArtifactRef,
    CheckpointCommand,
    CriterionEvidence,
    EvidenceResult,
    GateCheck,
    MissionCheckpointSpec,
    MissionOperation,
    MissionState,
    TransitionCommand,
    TrustedGateFacts,
    VerificationReport,
)
from aeo_contracts.runtime import RuntimeBinding
from aeo_contracts.verification import (
    VerificationBinding,
    VerificationReason,
    VerificationResult,
    case_set_digest,
)
from sqlalchemy import select

from aeo_platform.authority import active_member_role, check_mission_authority, database_clock
from aeo_platform.authority_models import AuthorityPermit
from aeo_platform.budgets import claim_budget, reserve_budget, settle_budget
from aeo_platform.docker_case_verifier import DockerProtectedRunner
from aeo_platform.local_mission_start import _Preparation
from aeo_platform.mission_models import MissionEvent
from aeo_platform.mission_workspace_custody import WorkspaceCustody, _current, _usage
from aeo_platform.missions import record_mission_checkpoint, transition_mission
from aeo_platform.models import ArtifactMetadata, ArtifactUploadReservation, AuditEvent, Goal
from aeo_platform.portfolio import request_lease_reconciliation
from aeo_platform.runtime_protocol import sha256_bytes
from aeo_platform.verification import IndependentVerifier, evaluate_verification_gate

_MAX_EVIDENCE_BYTES = 2 * 1024 * 1024
_MEDIA = "application/json"


class LocalVerificationDenied(ValueError):
    """No raw oracle, source or runner output in diagnostics."""


async def _settled_permits(session, binding):
    return frozenset(
        await session.scalars(
            select(AuthorityPermit.id)
            .where(
                AuthorityPermit.tenant_id == binding.tenant_id,
                AuthorityPermit.mission_id == binding.mission_id,
                AuthorityPermit.state == "settled",
            )
            .limit(513)
        )
    )


async def _execution_usage(session, binding, mission, snapshots, hold_id=None):
    usage = await _usage(
        session,
        binding,
        await _settled_permits(session, binding),
        baseline_digest=snapshots.baseline.digest,
        candidate_digest=snapshots.candidate.digest,
        verification_hold=hold_id,
    )
    checkpoint = mission.checkpoint
    event = await session.scalar(
        select(MissionEvent).where(
            MissionEvent.tenant_id == binding.tenant_id,
            MissionEvent.mission_id == binding.mission_id,
            MissionEvent.sequence == checkpoint.sequence + 1,
            MissionEvent.previous_state == MissionState.EXECUTING,
            MissionEvent.state == MissionState.VERIFYING,
        )
    )
    if (
        event is None
        or event.artifact_digest != snapshots.candidate.digest
        or event.evidence_digest
        != digest_tool_arguments(
            {
                "checkpoint": contract_digest(checkpoint.checkpoint),
                "usage": usage.digest,
            }
        )
    ):
        raise LocalVerificationDenied("execution_evidence_mismatch")
    return usage


async def _required(session, binding, mission, verifier, coordinator):
    start = await session.get(AuditEvent, uuid5(uuid5(binding.run_id, "prepare"), "started"))
    end = await session.get(AuditEvent, uuid5(uuid5(binding.run_id, "prepare"), "settled"))
    if (
        start is None
        or end is None
        or start.tenant_id != binding.tenant_id
        or end.tenant_id != binding.tenant_id
        or start.action != "runtime.preparation.started"
        or end.action != "runtime.preparation.settled"
        or start.details.get("required_oracles") != end.details.get("required_oracles")
    ):
        raise LocalVerificationDenied("preparation_pins_missing")
    owner = await session.scalar(
        select(Goal.owner_id).where(
            Goal.tenant_id == binding.tenant_id,
            Goal.id == binding.goal_id,
            Goal.current_version == binding.goal_version,
        )
    )
    if owner is None or await active_member_role(session, binding.tenant_id, owner) is None:
        raise LocalVerificationDenied("oracle_owner_not_current")
    criteria = tuple(c for c in mission.spec.acceptance if c.required)
    if not 1 <= len(criteria) <= 4 or any(c.kind != AcceptanceKind.TEST for c in criteria):
        raise LocalVerificationDenied("unsupported_verification_plan")
    pins = []
    entries = []
    for criterion in criteria:
        entry = next(
            (
                e
                for e in verifier.registry.entries
                if (e.registration.tenant_id, e.registration.asset_id, e.registration.command_ref)
                == (binding.tenant_id, binding.asset_id, criterion.verifier_ref)
            ),
            None,
        )
        if entry is None:
            raise LocalVerificationDenied("oracle_missing")
        registration = entry.registration
        if (
            registration.owner_id != owner
            or registration.authority_epoch != binding.authority_epoch
            or registration.verifier_id != verifier.identity.id
            or registration.verifier_id == registration.runner_id
            or coordinator.id in {registration.verifier_id, registration.runner_id}
            or binding.principal.id in {registration.verifier_id, registration.runner_id}
        ):
            raise LocalVerificationDenied("independent_identity_required")
        pins.append([criterion.id, entry.pin.model_dump(mode="json")])
        entries.append(entry)
    if pins != start.details.get("required_oracles") or len(
        {e.pin.command_ref for e in entries}
    ) != len(entries):
        raise LocalVerificationDenied("oracle_pin_changed")
    plan = digest_tool_arguments(
        {
            "kind": "single_local_task_v1",
            "binding": contract_digest(binding),
            "mission": contract_digest(mission.spec),
            "warrant": contract_digest(mission.warrant),
            "runner": start.details.get("runner_version"),
            "required_oracles": pins,
        }
    )
    if plan != start.details.get("plan_digest") or plan != end.details.get("plan_digest"):
        raise LocalVerificationDenied("preparation_plan_changed")
    return criteria, tuple(entries)


def _observation_document(observation):
    record = observation.record
    if (
        record.evidence.receipt is None
        or observation.report is None
        or record.evidence.counts is None
        or record.evidence.result is VerificationResult.BLOCKED
    ):
        raise LocalVerificationDenied("verification_unconfirmed")
    # Reports are structured output from the protected host adapter. No
    # candidate stdout or hidden expected output is retained in them.
    return {"record": record.model_dump(mode="json"), "report": observation.report.decode("utf-8")}


@dataclass(frozen=True, slots=True, repr=False)
class _VerifiedGate:
    actor: Principal
    coordinator: Principal
    binding: RuntimeBinding
    original_revision: int
    original_checkpoint_digest: str
    new_checkpoint: MissionCheckpointSpec
    report: VerificationReport
    passed: bool
    evidence_digest: str

    async def resolve(self, session, *, context, mission, command):
        if context.actor != self.actor or context.mission_id != self.binding.mission_id:
            return None
        current, lease, _ = await _current(
            session, self.coordinator, self.binding, {MissionState.VERIFYING}
        )
        if current != mission:
            return None
        if (
            isinstance(command, CheckpointCommand)
            and context.operation is MissionOperation.CHECKPOINT
            and mission.row_version == self.original_revision
            and mission.checkpoint.digest == self.original_checkpoint_digest
            and command.checkpoint == self.new_checkpoint
        ):
            checks = (GateCheck.ACTOR_AUTHORIZED, GateCheck.CHECKPOINT_VERIFIED)
        elif (
            self.passed
            and isinstance(command, TransitionCommand)
            and context.operation is MissionOperation.TRANSITION
            and context.target_state is MissionState.READY_TO_DELIVER
            and mission.checkpoint.checkpoint == self.new_checkpoint
        ):
            checks = (
                GateCheck.ACTOR_AUTHORIZED,
                GateCheck.CURRENT_AUTHORITY,
                GateCheck.VERIFICATION_COMPLETE,
                GateCheck.EXTERNAL_RECONCILED,
                GateCheck.WITHIN_BUDGET,
                GateCheck.FILE_SCOPE_VERIFIED,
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
            evidence_digest=self.evidence_digest,
            warrant=mission.warrant,
            policy_decision_id=decision.decision_id,
            artifact_digest=self.report.artifact_digest,
            verification=self.report,
        )


@dataclass(frozen=True, slots=True, repr=False)
class LocalMissionVerifier:
    custody: WorkspaceCustody
    verifier: IndependentVerifier
    configured_principal: Principal

    def __post_init__(self):
        if (
            self.verifier.identity != self.configured_principal
            or self.configured_principal.type is not PrincipalType.SERVICE_WORKER
            or not self.verifier.runners
            or any(not isinstance(r, DockerProtectedRunner) for r in self.verifier.runners)
        ):
            raise LocalVerificationDenied("installed_independent_runner_required")

    async def verify(self, coordinator: Principal, binding: RuntimeBinding):
        actor = self.verifier.identity
        if actor.tenant_id != binding.tenant_id or actor.id in {
            coordinator.id,
            binding.principal.id,
        }:
            raise LocalVerificationDenied("independent_identity_required")
        sessions = self.custody.sessions
        if any(
            not runner.executor.custody_matches(
                binding,
                executor=runner.identity,
                coordinator=coordinator,
                phase=MissionState.VERIFYING,
                sessions=sessions,
            )
            for runner in self.verifier.runners
        ):
            raise LocalVerificationDenied("bound_sandbox_custody_required")
        operation = uuid5(binding.run_id, "independent-verification")
        claim_id = uuid5(operation, "claim")
        started = False
        try:
            async with sessions.begin() as session:
                mission, lease, asset = await _current(
                    session, coordinator, binding, {MissionState.VERIFYING}
                )
                if mission.checkpoint is None or len(mission.checkpoint.checkpoint.artifacts) != 2:
                    raise LocalVerificationDenied("initial_checkpoint_required")
                snapshots = await self.custody._load_in_transaction(session, coordinator, binding)
                usage = await _execution_usage(session, binding, mission, snapshots)
                criteria, entries = await _required(
                    session, binding, mission, self.verifier, coordinator
                )
                verification_binding = VerificationBinding(
                    tenant_id=binding.tenant_id,
                    asset_id=binding.asset_id,
                    mission_id=binding.mission_id,
                    goal_version=binding.goal_version,
                    plan_version=binding.plan_version,
                    policy_version=binding.policy_version,
                    warrant_version=binding.warrant_version,
                    authority_epoch=binding.authority_epoch,
                    executor=binding.principal,
                    risk=mission.warrant.scope.max_risk,
                    input_digest=snapshots.baseline.digest,
                    artifact_digest=snapshots.candidate.digest,
                )
                seconds = 2 * sum(entry.registration.timeout_seconds for entry in entries) + 8
                now = await database_clock(session)
                if (
                    seconds > 300
                    or now + timedelta(seconds=seconds + 2)
                    >= min(lease.expires_at, lease.hard_deadline)
                    or now + timedelta(seconds=seconds)
                    >= mission.started_at
                    + timedelta(seconds=mission.spec.resources.max_elapsed_seconds)
                ):
                    raise LocalVerificationDenied("verification_window_insufficient")
                action_digest = digest_tool_arguments(
                    {
                        "binding": contract_digest(verification_binding),
                        "checkpoint": mission.checkpoint.digest,
                        "pins": [entry.pin.model_dump(mode="json") for entry in entries],
                        "seconds": seconds,
                        "verifier": str(actor.id),
                    }
                )
                hold = await reserve_budget(
                    session,
                    ReservationRequest(
                        tenant_id=binding.tenant_id,
                        goal_id=binding.goal_id,
                        goal_version=binding.goal_version,
                        mission_id=binding.mission_id,
                        operation_id=operation,
                        action_digest=action_digest,
                        amount=BudgetUnits(
                            cost_microusd=0,
                            requests=2 * len(entries),
                            steps=2 * len(entries),
                            seconds=seconds,
                        ),
                        lease_seconds=seconds,
                    ),
                )
                claim = await claim_budget(
                    session,
                    tenant_id=binding.tenant_id,
                    reservation_id=hold.id,
                    claim_id=claim_id,
                    action_digest=action_digest,
                )
                if not claim.newly_started:
                    raise LocalVerificationDenied("verification_already_started")
                preparation = _Preparation(hold.id, operation, claim_id, action_digest, seconds)
                session.add(
                    AuditEvent(
                        id=uuid5(operation, "started"),
                        tenant_id=binding.tenant_id,
                        actor=f"service_worker:{actor.id}",
                        action="verification.started",
                        resource_type="mission",
                        resource_id=str(binding.mission_id),
                        outcome="started",
                        correlation_id=binding.run_id,
                        details={
                            "reservation_id": str(hold.id),
                            "action_digest": action_digest,
                            "checkpoint_digest": mission.checkpoint.digest,
                        },
                    )
                )
            started = True
            began = time.monotonic()

            async def current():
                async with sessions.begin() as session:
                    live, _, _ = await _current(
                        session, coordinator, binding, {MissionState.VERIFYING}
                    )
                    return live.row_version == mission.row_version and await preparation.current(
                        session, binding
                    )

            baseline_binding = verification_binding.model_copy(
                update={"artifact_digest": snapshots.baseline.digest}
            )
            documents = []
            records = []
            baseline_valid = []
            async with asyncio.timeout(seconds - 4):
                for criterion, entry in zip(criteria, entries, strict=True):
                    baseline = await self.verifier.observe_async(
                        baseline_binding,
                        entry.pin,
                        input_bytes=snapshots.baseline.artifact,
                        artifact=snapshots.baseline.artifact,
                        current=current,
                    )
                    baseline_doc = _observation_document(baseline)
                    counts = baseline.record.evidence.counts
                    baseline_valid.append(
                        counts.total == len(entry.registration.required_case_ids)
                        and counts.passed + counts.failed == counts.total
                        and baseline.record.evidence.verified_case_set_digest
                        == case_set_digest(entry.registration.required_case_ids)
                        and baseline.record.evidence.reason
                        in {VerificationReason.TEST_FAILURE, VerificationReason.VERIFIED}
                    )
                    candidate = await self.verifier.observe_async(
                        verification_binding,
                        entry.pin,
                        input_bytes=snapshots.baseline.artifact,
                        artifact=snapshots.candidate.artifact,
                        current=current,
                    )
                    documents.append(
                        {
                            "criterion_id": criterion.id,
                            "baseline": baseline_doc,
                            "candidate": _observation_document(candidate),
                        }
                    )
                    records.append(candidate.record)
            body = json.dumps(
                {
                    "kind": "verification.local_cli_v1",
                    "runtime_binding_digest": contract_digest(binding),
                    "input_checkpoint_digest": mission.checkpoint.digest,
                    "observations": documents,
                },
                sort_keys=True,
                ensure_ascii=True,
                separators=(",", ":"),
            ).encode("ascii")
            if not 0 < len(body) <= _MAX_EVIDENCE_BYTES:
                raise LocalVerificationDenied("verification_evidence_limit")
            ref = ArtifactRef(id=uuid5(operation, "evidence"), digest=sha256_bytes(body))
            key = f"mission-workspaces/{binding.tenant_id}/{binding.mission_id}/{binding.run_id}/{ref.id}/{ref.digest[7:]}.json"
            report = VerificationReport(
                evidence_id=ref.id,
                verifier=actor,
                artifact_digest=snapshots.candidate.digest,
                report_digest=ref.digest,
                results=tuple(
                    CriterionEvidence(
                        criterion_id=criterion.id,
                        result=EvidenceResult.INCONCLUSIVE
                        if not valid
                        else EvidenceResult.PASS
                        if rec.evidence.result is VerificationResult.PASS
                        else EvidenceResult.FAIL,
                        evidence_digest=rec.digest,
                        tests_executed=rec.evidence.counts.total,
                    )
                    for criterion, rec, valid in zip(criteria, records, baseline_valid, strict=True)
                ),
            )
            async with sessions.begin() as session:
                await _current(session, coordinator, binding, {MissionState.VERIFYING})
                if not await preparation.current(session, binding):
                    raise LocalVerificationDenied("verification_revoked")
                session.add(
                    ArtifactUploadReservation(
                        storage_key=key,
                        expires_at=await database_clock(session) + timedelta(minutes=5),
                    )
                )
            async with sessions.begin() as session:
                await self.custody._lock_uploads(session, (key,))
                await self.custody.store.put_bytes(
                    key, body, content_type=_MEDIA, sha256=ref.digest[7:]
                )
            async with sessions.begin() as session:
                live, _, asset = await _current(
                    session, coordinator, binding, {MissionState.VERIFYING}
                )
                if live != mission or not await preparation.current(session, binding):
                    raise LocalVerificationDenied("verification_changed")
                fresh = await self.custody._load_in_transaction(session, coordinator, binding)
                if (
                    fresh.baseline.artifact != snapshots.baseline.artifact
                    or fresh.candidate.artifact != snapshots.candidate.artifact
                ):
                    raise LocalVerificationDenied("verification_artifact_changed")
                if await _execution_usage(session, binding, live, fresh, hold.id) != usage:
                    raise LocalVerificationDenied("execution_changed")
                _, current_entries = await _required(
                    session, binding, live, self.verifier, coordinator
                )
                if current_entries != entries:
                    raise LocalVerificationDenied("oracle_pin_changed")
                uploads = await self.custody._lock_uploads(session, (key,))
                stored = await self.custody.store.get_bytes(key, max_bytes=_MAX_EVIDENCE_BYTES)
                if stored != body or sha256_bytes(stored) != ref.digest:
                    raise LocalVerificationDenied("verification_evidence_changed")
                now = await database_clock(session)
                passed = (
                    all(baseline_valid)
                    and evaluate_verification_gate(
                        self.verifier.registry,
                        verification_binding,
                        tuple(e.pin for e in entries),
                        tuple(records),
                        input_bytes=fresh.baseline.artifact,
                        artifact=fresh.candidate.artifact,
                        now=now,
                    ).satisfied
                )
                elapsed = max(1, math.ceil(time.monotonic() - began))
                if elapsed > seconds or not await preparation.current(session, binding):
                    raise LocalVerificationDenied("verification_budget_unconfirmed")
                settled = await settle_budget(
                    session,
                    tenant_id=binding.tenant_id,
                    reservation_id=hold.id,
                    claim_id=claim_id,
                    settlement=BudgetSettlement(
                        actual=BudgetUnits(
                            cost_microusd=0,
                            requests=2 * len(entries),
                            steps=2 * len(entries),
                            seconds=elapsed,
                        ),
                        cost_measured=False,
                        evidence_digest=ref.digest,
                    ),
                )
                if settled.status is not ReservationStatus.SETTLED:
                    raise LocalVerificationDenied("verification_budget_overrun")
                old = live.checkpoint.checkpoint
                steps = old.consumed_steps + 2 * len(entries)
                elapsed_total = max(
                    usage.seconds + elapsed,
                    old.consumed_seconds,
                    math.ceil((now - live.started_at).total_seconds()),
                )
                checkpoint = old.model_copy(
                    update={
                        "step_id": steps,
                        "consumed_steps": steps,
                        "consumed_seconds": elapsed_total,
                        "artifacts": (*old.artifacts, ref),
                    }
                )
                if (
                    steps > live.spec.resources.max_steps
                    or elapsed_total > live.spec.resources.max_elapsed_seconds
                ):
                    passed = False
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
                await session.flush()
                gate = _VerifiedGate(
                    actor,
                    coordinator,
                    binding,
                    live.row_version,
                    live.checkpoint.digest,
                    checkpoint,
                    report,
                    passed,
                    ref.digest,
                )
                recorded = await record_mission_checkpoint(
                    session,
                    actor=actor,
                    mission_id=binding.mission_id,
                    resolver=gate,
                    command=CheckpointCommand(
                        operation_id=uuid5(operation, "checkpoint"),
                        expected_row_version=live.row_version,
                        checkpoint=checkpoint,
                    ),
                )
                result = recorded
                if passed:
                    result = await transition_mission(
                        session,
                        actor=actor,
                        mission_id=binding.mission_id,
                        resolver=gate,
                        command=TransitionCommand(
                            operation_id=uuid5(operation, "ready"),
                            expected_row_version=recorded.mission.row_version,
                            target=MissionState.READY_TO_DELIVER,
                        ),
                    )
                for upload in uploads:
                    await session.delete(upload)
                session.add(
                    AuditEvent(
                        id=uuid5(operation, "settled"),
                        tenant_id=binding.tenant_id,
                        actor=f"service_worker:{actor.id}",
                        action="verification.settled",
                        resource_type="mission",
                        resource_id=str(binding.mission_id),
                        outcome="pass" if passed else "not_accepted",
                        correlation_id=binding.run_id,
                        details={
                            "reservation_id": str(hold.id),
                            "evidence_digest": ref.digest,
                            "report_digest": contract_digest(report),
                        },
                    )
                )
                return result.mission
        except (Exception, asyncio.CancelledError):
            if started:
                try:
                    async with asyncio.timeout(5), sessions.begin() as session:
                        await request_lease_reconciliation(
                            session,
                            actor=coordinator,
                            lease_id=binding.resource_lease_id,
                            fence=binding.resource_lease_fence,
                        )
                except Exception:
                    pass
            raise
