"""Verified PR admission for disposable, prepublished or create-only mission heads.

The installed worker owns the push transport; this resolver gates each effect.
"""

import asyncio
import math
import re
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid4, uuid5

from aeo_contracts.authority import RuntimeFacts
from aeo_contracts.budgets import (
    UNIT_FIELDS,
    BudgetSettlement,
    BudgetUnits,
    ReservationStatus,
    utc_month_start,
)
from aeo_contracts.governance import (
    ActionKind,
    ActionPermit,
    ActionRequest,
    ActionTarget,
    DecisionOutcome,
    ExecutionOutcome,
    PolicyDecision,
    Principal,
    PrincipalType,
    RiskClass,
    contract_digest,
    digest_tool_arguments,
)
from aeo_contracts.missions import (
    CriterionEvidence,
    DeliveryKind,
    EvidenceResult,
    GateCheck,
    MissionOperation,
    MissionState,
    TransitionCommand,
    TrustedGateFacts,
    VerificationReport,
)
from aeo_contracts.pr_delivery import DeliveryState, PRDeliveryPins
from aeo_contracts.runtime import RuntimeBinding
from aeo_contracts.verification import (
    EvidenceRecord,
    RunnerProfile,
    VerificationBinding,
    VerificationReason,
    VerificationResult,
    case_set_digest,
)
from sqlalchemy import select

from aeo_platform.authority import (
    approval_rows,
    database_clock,
    decision_record,
    effective_epoch,
    lock_authority,
    persist_decision,
)
from aeo_platform.authority_gateway import APPROVAL_WINDOW, PostgresAuthorizationStore
from aeo_platform.authority_models import AuthorityApproval, AuthorityDecision, AuthorityPermit
from aeo_platform.budget_models import BudgetReservation
from aeo_platform.budgets import (
    _locked_accounts,
    _request_digest,
    get_budget_reservation,
    reserve_budget,
)
from aeo_platform.git_workspace import (
    MAX_SNAPSHOT_BYTES,
    GitSnapshot,
    GitSnapshotLoader,
    changed_paths,
)
from aeo_platform.governance import GatewayAuthorizer, evaluate_action
from aeo_platform.local_git_delivery import CanonicalHead, DisposableGitRemote, derive_head
from aeo_platform.local_mission_verification import _MAX_EVIDENCE_BYTES, _required
from aeo_platform.mission_models import MissionCheckpoint, MissionEvent
from aeo_platform.mission_workspace_custody import WorkspaceCustody, _current, _key, _scope
from aeo_platform.missions import _checkpoint_view, transition_mission
from aeo_platform.models import ArtifactMetadata, Asset, AuditEvent
from aeo_platform.portfolio import request_lease_reconciliation
from aeo_platform.pr_delivery_models import PRDeliveryIntent
from aeo_platform.runtime_protocol import sha256_bytes
from aeo_platform.test_reports import parse_json_bytes, parse_structured_report
from aeo_platform.verification import (
    IndependentVerifier,
    ProtectedTestRegistry,
    evaluate_verification_gate,
)

_STATES = {MissionState.READY_TO_DELIVER, MissionState.WAITING_APPROVAL, MissionState.DELIVERING}
# Two logical operations: establish the ref (materialize or verify) and the PR action.
# The existing gateway atomically reserves these units before dispatch.
_QUOTE = BudgetUnits(cost_microusd=0, requests=2, steps=2, seconds=30)


def _hard_deadline(mission, lease):
    return min(
        lease.hard_deadline,
        mission.warrant.expires_at,
        mission.started_at + timedelta(seconds=mission.spec.resources.max_elapsed_seconds),
    )


class VerifiedDeliveryDenied(ValueError):
    """Bounded diagnosis without artifact bytes, paths or remote data."""


@dataclass(frozen=True, slots=True, repr=False)
class VerifiedCandidate:
    baseline: GitSnapshot
    candidate: GitSnapshot
    checkpoint_digest: str
    verification_digest: str
    head: CanonicalHead
    paths: tuple[str, ...]


async def _artifact(session, custody, binding, asset, ref, *, key, media, limit):
    row = await session.scalar(
        select(ArtifactMetadata).where(
            ArtifactMetadata.tenant_id == binding.tenant_id, ArtifactMetadata.id == ref.id
        )
    )
    if not (
        row is not None
        and row.storage_key == key
        and row.media_type == media
        and row.sha256 == ref.digest[7:]
        and row.classification == asset.data_class.value
        and 0 < row.size_bytes <= limit
    ):
        raise VerifiedDeliveryDenied("delivery_artifact_metadata_mismatch")
    body = await custody.store.get_bytes(key, max_bytes=limit)
    if len(body) != row.size_bytes or sha256_bytes(body) != ref.digest:
        raise VerifiedDeliveryDenied("delivery_artifact_digest_mismatch")
    return body


async def _mission_event(session, binding, operation):
    return await session.scalar(
        select(MissionEvent).where(
            MissionEvent.tenant_id == binding.tenant_id,
            MissionEvent.mission_id == binding.mission_id,
            MissionEvent.operation_id == operation,
        )
    )


def _read_record(document, expected, entry, verifier, runner, *, baseline):
    if not isinstance(document, dict) or set(document) != {"record", "report"}:
        raise VerifiedDeliveryDenied("verification_document_mismatch")
    record = EvidenceRecord.model_validate(document["record"])
    evidence, receipt = record.evidence, record.evidence.receipt
    if (
        evidence.binding != expected
        or evidence.pin != entry.pin
        or evidence.verifier != verifier
        or receipt is None
        or receipt.runner != runner
        or receipt.binding != expected
        or receipt.pin != entry.pin
        or receipt.profile != RunnerProfile.SANDBOX_STRUCTURED_V1
        or evidence.profile != receipt.profile
        or receipt.runner_version != entry.registration.runner_version
        or evidence.counts is None
        or evidence.verified_input_digest != expected.input_digest
        or evidence.verified_artifact_digest != expected.artifact_digest
        or evidence.verified_oracle_digest != entry.pin.oracle_digest
        or not isinstance(document["report"], str)
    ):
        raise VerifiedDeliveryDenied("verification_record_mismatch")
    report = document["report"].encode("utf-8")
    parsed = parse_structured_report(report)
    if (
        receipt.report_digest != sha256_bytes(report)
        or parsed.counts != evidence.counts
        or set(case.case_id for case in parsed.cases) != set(entry.registration.required_case_ids)
        or evidence.verified_case_set_digest
        != case_set_digest(entry.registration.required_case_ids)
        or parsed.counts.total != parsed.counts.passed + parsed.counts.failed
        or not parsed.counts.total
        or receipt.exit_code != (0 if parsed.counts.all_passed else 1)
        or evidence.result
        != (VerificationResult.PASS if parsed.counts.all_passed else VerificationResult.FAIL)
        or evidence.reason
        != (
            VerificationReason.VERIFIED
            if parsed.counts.all_passed
            else VerificationReason.TEST_FAILURE
        )
        or evidence.reason not in {VerificationReason.TEST_FAILURE, VerificationReason.VERIFIED}
        or evidence.result
        not in (
            {VerificationResult.PASS, VerificationResult.FAIL}
            if baseline
            else {VerificationResult.PASS}
        )
        or receipt.started_at < entry.approval.approved_at
        or receipt.finished_at - receipt.started_at
        > timedelta(seconds=entry.registration.timeout_seconds)
    ):
        raise VerifiedDeliveryDenied("verification_report_mismatch")
    return record


async def _load_verified_candidate(
    session,
    custody: WorkspaceCustody,
    coordinator: Principal,
    binding: RuntimeBinding,
    registry: ProtectedTestRegistry,
    verifier: Principal,
    runner: Principal,
) -> VerifiedCandidate:
    """Read original seal, exact independent report, current registry and settlement.

    WorkspaceCustody.load is intentionally limited to VERIFYING/READY. Reuse
    its current lease and scope checks; re-open the same immutable object
    keys in the later delivery states without relaxing the shared loader.
    """
    mission, _, asset = await _current(session, coordinator, binding, _STATES)
    if (
        mission.spec.delivery != DeliveryKind.PULL_REQUEST
        or mission.warrant is None
        or mission.checkpoint is None
        or ActionKind.CREATE_PR not in mission.warrant.scope.actions
        or ActionKind.CREATE_PR not in asset.approval_actions
        or any(
            actor.tenant_id != binding.tenant_id or actor.type != PrincipalType.SERVICE_WORKER
            for actor in (coordinator, verifier, runner)
        )
        or len({coordinator.id, verifier.id, runner.id, binding.principal.id}) != 4
    ):
        raise VerifiedDeliveryDenied("verified_delivery_scope_denied")
    current = mission.checkpoint
    checkpoint = current.checkpoint
    op = uuid5(binding.run_id, "independent-verification")
    if (
        checkpoint.task_id != binding.run_id
        or checkpoint.has_unknown_effects
        or checkpoint.plan_version != binding.plan_version
        or checkpoint.warrant_version != binding.warrant_version
        or checkpoint.policy_version != binding.policy_version
        or checkpoint.base_commit != mission.spec.target.base_commit
        or len(checkpoint.artifacts) != 3
        or checkpoint.artifacts[0].id != uuid5(binding.run_id, "baseline")
        or checkpoint.artifacts[1].id != uuid5(binding.run_id, "candidate")
        or checkpoint.artifacts[2].id != uuid5(op, "evidence")
        or mission.verified_artifact_digest is None
        or mission.verified_artifact_digest != mission.candidate_artifact_digest
        or mission.verified_artifact_digest != checkpoint.artifact_digest
        or checkpoint.workspace_digest != checkpoint.artifact_digest
        or checkpoint.artifacts[1].digest != checkpoint.artifact_digest
    ):
        raise VerifiedDeliveryDenied("verified_checkpoint_missing")
    base_ref, candidate_ref, evidence_ref = checkpoint.artifacts
    sealed = await _mission_event(session, binding, uuid5(binding.run_id, "seal-checkpoint"))
    verifying = await _mission_event(session, binding, uuid5(binding.run_id, "enter-verifying"))
    verified_checkpoint = await _mission_event(session, binding, uuid5(op, "checkpoint"))
    ready = await _mission_event(session, binding, uuid5(op, "ready"))
    if not (
        sealed is not None
        and verifying is not None
        and verified_checkpoint is not None
        and ready is not None
        and sealed.actor_id == coordinator.id
        and sealed.actor_type == PrincipalType.SERVICE_WORKER
        and sealed.checkpoint_id is not None
        and verifying.previous_event_id == sealed.id
        and verifying.state == MissionState.VERIFYING
        and verified_checkpoint.previous_event_id == verifying.id
        and verified_checkpoint.checkpoint_id == current.id
        and verified_checkpoint.sequence == current.sequence
        and ready.previous_event_id == verified_checkpoint.id
        and ready.sequence == current.sequence + 1 <= mission.row_version
        and ready.previous_state == MissionState.VERIFYING
        and ready.state == MissionState.READY_TO_DELIVER
        and ready.actor_type == PrincipalType.SERVICE_WORKER
        and ready.actor_id == verified_checkpoint.actor_id == verifier.id
        and ready.plan_version == binding.plan_version
        and ready.artifact_digest == checkpoint.artifact_digest
        and ready.verification_id == evidence_ref.id
        and ready.verification_digest == ready.evidence_digest == evidence_ref.digest
        and ready.spec_digest == contract_digest(mission.spec)
        and ready.warrant_digest == contract_digest(mission.warrant)
    ):
        raise VerifiedDeliveryDenied("independent_ready_event_missing")
    old_row = await session.scalar(
        select(MissionCheckpoint).where(
            MissionCheckpoint.tenant_id == binding.tenant_id,
            MissionCheckpoint.mission_id == binding.mission_id,
            MissionCheckpoint.id == sealed.checkpoint_id,
        )
    )
    if old_row is None:
        raise VerifiedDeliveryDenied("original_seal_missing")
    old = _checkpoint_view(old_row)
    if (
        old.sequence != sealed.sequence
        or old.checkpoint.artifacts != (base_ref, candidate_ref)
        or old.checkpoint.artifact_digest != checkpoint.artifact_digest
        or old.checkpoint.has_unknown_effects
    ):
        raise VerifiedDeliveryDenied("original_seal_mismatch")
    # Explicit reads keep the asynchronous object access sequential and bounded.
    baseline = GitSnapshot.parse(
        await _artifact(
            session,
            custody,
            binding,
            asset,
            base_ref,
            key=_key(binding, base_ref),
            media="application/x-tar",
            limit=MAX_SNAPSHOT_BYTES,
        )
    )
    candidate = GitSnapshot.parse(
        await _artifact(
            session,
            custody,
            binding,
            asset,
            candidate_ref,
            key=_key(binding, candidate_ref),
            media="application/x-tar",
            limit=MAX_SNAPSHOT_BYTES,
        )
    )
    _scope(mission, asset, baseline, candidate)
    paths = changed_paths(baseline, candidate)
    if (
        baseline.digest != base_ref.digest
        or candidate.digest != candidate_ref.digest
        or not paths
        or len(paths) != checkpoint.changed_files
    ):
        raise VerifiedDeliveryDenied("verified_tree_mismatch")
    evidence_key = (
        f"mission-workspaces/{binding.tenant_id}/{binding.mission_id}/{binding.run_id}/"
        f"{evidence_ref.id}/{evidence_ref.digest[7:]}.json"
    )
    body = await _artifact(
        session,
        custody,
        binding,
        asset,
        evidence_ref,
        key=evidence_key,
        media="application/json",
        limit=_MAX_EVIDENCE_BYTES,
    )
    document = parse_json_bytes(body, max_bytes=_MAX_EVIDENCE_BYTES)
    criteria, entries = await _required(
        session, binding, mission, IndependentVerifier(registry, verifier, ()), coordinator
    )
    if (
        not isinstance(document, dict)
        or set(document)
        != {"kind", "runtime_binding_digest", "input_checkpoint_digest", "observations"}
        or document["kind"] != "verification.local_cli_v1"
        or document["runtime_binding_digest"] != contract_digest(binding)
        or document["input_checkpoint_digest"] != old.digest
        or not isinstance(document["observations"], list)
        or len(document["observations"]) != len(criteria)
        or any(entry.registration.runner_id != runner.id for entry in entries)
    ):
        raise VerifiedDeliveryDenied("verification_provenance_mismatch")
    vb = VerificationBinding(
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
        input_digest=baseline.digest,
        artifact_digest=candidate.digest,
    )
    records = []
    all_runs = set()
    for row, criterion, entry in zip(document["observations"], criteria, entries, strict=True):
        if (
            not isinstance(row, dict)
            or set(row) != {"criterion_id", "baseline", "candidate"}
            or row["criterion_id"] != criterion.id
        ):
            raise VerifiedDeliveryDenied("verification_criterion_mismatch")
        before = _read_record(
            row["baseline"],
            vb.model_copy(update={"artifact_digest": baseline.digest}),
            entry,
            verifier,
            runner,
            baseline=True,
        )
        after = _read_record(row["candidate"], vb, entry, verifier, runner, baseline=False)
        for record in (before, after):
            run_id = record.evidence.receipt.run_id
            if run_id in all_runs or record.evidence.produced_at > ready.recorded_at:
                raise VerifiedDeliveryDenied("verification_run_reused")
            all_runs.add(run_id)
        records.append(after)
    now = await database_clock(session)
    if not evaluate_verification_gate(
        registry,
        vb,
        tuple(entry.pin for entry in entries),
        tuple(records),
        input_bytes=baseline.artifact,
        artifact=candidate.artifact,
        now=now,
    ).satisfied:
        raise VerifiedDeliveryDenied("verification_gate_denied")
    report = VerificationReport(
        evidence_id=evidence_ref.id,
        verifier=verifier,
        artifact_digest=candidate.digest,
        report_digest=evidence_ref.digest,
        results=tuple(
            CriterionEvidence(
                criterion_id=criterion.id,
                result=EvidenceResult.PASS,
                evidence_digest=rec.digest,
                tests_executed=rec.evidence.counts.total,
            )
            for criterion, rec in zip(criteria, records, strict=True)
        ),
    )
    started = await session.get(AuditEvent, uuid5(op, "started"))
    settled = await session.get(AuditEvent, uuid5(op, "settled"))
    if not (
        started is not None
        and settled is not None
        and started.tenant_id == settled.tenant_id == binding.tenant_id
        and started.actor == settled.actor == f"service_worker:{verifier.id}"
        and started.action == "verification.started"
        and settled.action == "verification.settled"
        and started.correlation_id == settled.correlation_id == binding.run_id
        and started.resource_id == settled.resource_id == str(binding.mission_id)
        and started.details.get("checkpoint_digest") == old.digest
        and settled.outcome == "pass"
        and settled.details.get("evidence_digest") == evidence_ref.digest
        and settled.details.get("report_digest") == contract_digest(report)
        and started.details.get("reservation_id") == settled.details.get("reservation_id")
    ):
        raise VerifiedDeliveryDenied("verification_settlement_missing")
    hold = await get_budget_reservation(
        session, tenant_id=binding.tenant_id, reservation_id=UUID(settled.details["reservation_id"])
    )
    if not (
        hold is not None
        and hold.status == ReservationStatus.SETTLED
        and hold.mission_id == binding.mission_id
        and hold.goal_id == binding.goal_id
        and hold.goal_version == binding.goal_version
        and hold.operation_id == op
        and hold.claim_id == uuid5(op, "claim")
        and hold.action_digest == started.details.get("action_digest")
        and hold.settlement is not None
        and hold.settlement.evidence_digest == evidence_ref.digest
        and hold.settlement.actual.requests == hold.settlement.actual.steps == 2 * len(criteria)
        and hold.settlement.actual.seconds > 0
    ):
        raise VerifiedDeliveryDenied("verification_budget_not_settled")
    live, _, _ = await _current(session, coordinator, binding, _STATES)
    if live != mission:
        raise VerifiedDeliveryDenied("verified_candidate_changed")
    head = derive_head(
        baseline,
        candidate,
        tenant_id=binding.tenant_id,
        mission_id=binding.mission_id,
        plan_version=binding.plan_version,
        verification_digest=evidence_ref.digest,
    )
    return VerifiedCandidate(baseline, candidate, current.digest, evidence_ref.digest, head, paths)


async def load_verified_candidate(
    session,
    custody: WorkspaceCustody,
    coordinator: Principal,
    binding: RuntimeBinding,
    registry: ProtectedTestRegistry,
    verifier: Principal,
    runner: Principal,
) -> VerifiedCandidate:
    try:
        return await _load_verified_candidate(
            session,
            custody,
            coordinator,
            binding,
            registry,
            verifier,
            runner,
        )
    except VerifiedDeliveryDenied:
        raise
    except Exception:
        # Pydantic/parser/storage failures may contain hidden test or raw data.
        raise VerifiedDeliveryDenied("verified_delivery_unavailable") from None


@dataclass(frozen=True, slots=True)
class PublishedRepository:
    tenant_id: UUID
    asset_id: UUID
    repository: str
    repository_id: int
    publish: bool = False

    def eligible(self, mission, asset):
        return not self.publish or (
            ActionKind.PUBLISH_DRAFT in mission.spec.permissions.requested_actions
            and ActionKind.PUBLISH_DRAFT in mission.warrant.scope.actions
            and ActionKind.PUBLISH_DRAFT in asset.approval_actions
        )


def draft_request(binding, principal, pins, paths, kind):
    return ActionRequest(
        principal=principal,
        mission_id=binding.mission_id,
        goal_id=binding.goal_id,
        warrant_version=binding.warrant_version,
        plan_version=binding.plan_version,
        policy_version=binding.policy_version,
        target=ActionTarget(
            kind=kind,
            asset_id=binding.asset_id,
            environment=pins.target.environment,
            args_digest=contract_digest(pins),
            base_commit=pins.target.base_commit,
            branch=pins.target.branch,
            target_branch=pins.target.base_branch,
            paths=paths,
            artifact_digest=pins.artifact_digest,
        ),
    )


async def github_asset(session, binding):
    row = await session.scalar(
        select(Asset)
        .where(
            Asset.tenant_id == binding.tenant_id,
            Asset.id == binding.asset_id,
            Asset.status == "active",
            Asset.asset_type == "repository",
        )
        .with_for_update(read=True)
    )
    if row is None:
        raise VerifiedDeliveryDenied("repository_unavailable")
    metadata = row.metadata_json
    slug = metadata.get("external_id")
    if not (
        metadata.get("provider") == "github"
        and isinstance(slug, str)
        and row.canonical_ref == f"https://github.com/{slug}"
    ):
        raise VerifiedDeliveryDenied("repository_identity_mismatch")
    return metadata


async def _repository(session, binding, source):
    metadata = await github_asset(session, binding)
    slug = metadata["external_id"]
    if isinstance(source, PublishedRepository):
        if not (
            (source.tenant_id, source.asset_id) == (binding.tenant_id, binding.asset_id)
            and slug == source.repository
            and not slug.casefold().startswith("fixture/")
            and "local_pr_fixture" not in metadata
            and type(metadata.get("github_repository_id")) is int
            and metadata["github_repository_id"] == source.repository_id
        ):
            raise VerifiedDeliveryDenied("published_repository_not_installed")
    elif metadata.get("local_pr_fixture") is not True or not slug.startswith("fixture/"):
        raise VerifiedDeliveryDenied("local_fixture_asset_required")
    return slug


async def _require_review_receipts(session, approvals):
    for approval in approvals:
        details = await session.scalar(
            select(AuditEvent.details).where(
                AuditEvent.tenant_id == approval.tenant_id,
                AuditEvent.action == "governance.approval.decided",
                AuditEvent.correlation_id == approval.id,
                AuditEvent.actor == f"human_user:{approval.approver_id}",
                AuditEvent.resource_type == "governance",
                AuditEvent.resource_id == str(approval.id),
                AuditEvent.outcome == "recorded",
            )
        )
        if not (
            details
            and details.get("decision_id") == str(approval.decision_id)
            and details.get("operation_id") == str(approval.operation_id)
            and details.get("binding_digest") == approval.binding_digest
            and details.get("approved") is True
            and re.fullmatch(r"sha256:[0-9a-f]{64}", details.get("validated_review_digest") or "")
        ):
            raise VerifiedDeliveryDenied("validated_review_required")


@dataclass(frozen=True, slots=True, repr=False)
class LocalVerifiedDelivery:
    """Installed resolver and fence for one verified, repository-bound operation."""

    custody: WorkspaceCustody
    coordinator: Principal
    binding: RuntimeBinding
    registry: ProtectedTestRegistry
    verifier: Principal
    runner: Principal
    material: VerifiedCandidate
    remote: DisposableGitRemote | PublishedRepository
    pins: PRDeliveryPins
    request: ActionRequest

    @classmethod
    async def prepare(
        cls,
        *,
        custody: WorkspaceCustody,
        coordinator: Principal,
        binding: RuntimeBinding,
        registry: ProtectedTestRegistry,
        verifier: Principal,
        runner: Principal,
        source: GitSnapshotLoader | PublishedRepository,
    ):
        binding = RuntimeBinding.model_validate(binding.model_dump(mode="python"))
        async with custody.sessions.begin() as session:
            mission, _, asset = await _current(
                session, coordinator, binding, {MissionState.READY_TO_DELIVER}
            )
            slug = await _repository(session, binding, source)
            material = await load_verified_candidate(
                session, custody, coordinator, binding, registry, verifier, runner
            )
        kind = ActionKind.CREATE_PR
        if isinstance(source, PublishedRepository):
            if (
                mission.spec.target.branch != f"aeo/{binding.mission_id}"
                or mission.spec.outcome_measurement is not None
                or len(material.head.oid) != 40
                or not source.eligible(mission, asset)
            ):
                raise VerifiedDeliveryDenied("published_branch_scope_denied")
            remote = source
            repository_id = source.repository_id
            operation = "published-github-draft"
            if source.publish:
                kind = ActionKind.PUBLISH_DRAFT
                operation = kind.value
        else:
            remote = await DisposableGitRemote.create(
                source,
                material.baseline,
                tenant_id=binding.tenant_id,
                mission_id=binding.mission_id,
                target=mission.spec.target,
            )
            repository_id = (remote.id.int & (2**63 - 1)) or 1
            operation = "local-fixture-pr-delivery"
        try:
            pins = PRDeliveryPins(
                operation_id=uuid5(binding.run_id, operation),
                tenant_id=binding.tenant_id,
                mission_id=binding.mission_id,
                plan_version=binding.plan_version,
                target=mission.spec.target,
                artifact_digest=material.candidate.digest,
                repository=slug,
                repository_id=repository_id,
                head_commit=material.head.oid,
            )
            request = draft_request(binding, binding.principal, pins, material.paths, kind)
            result = cls(
                custody,
                coordinator,
                binding,
                registry,
                verifier,
                runner,
                material,
                remote,
                pins,
                request,
            )
            async with custody.sessions.begin() as session:
                await result._fresh(session)
            return result
        except BaseException:
            if isinstance(remote, DisposableGitRemote):
                remote.close()
            raise

    def close(self):
        if isinstance(self.remote, DisposableGitRemote):
            self.remote.close()

    def authorizer(self):
        return GatewayAuthorizer(self._store())

    def _store(self):
        return _LocalDeliveryAuthorizationStore(
            self.custody.sessions,
            authenticated_principal=self.binding.principal,
            operation_id=self.pins.operation_id,
            runtime_facts_resolver=self,
            execution_fence=self,
        )

    async def wait_for_approval(self):
        """Record the exact review request and WAITING_APPROVAL in one transaction."""
        return await self._advance(MissionState.READY_TO_DELIVER, MissionState.WAITING_APPROVAL)

    async def review_ready(self, event_id: UUID) -> bool:
        """Poll the exact event, not the tenant inbox. Only enter_delivering can grant."""
        async with self.custody.sessions.begin() as session:
            mission, _, asset = await _current(
                session, self.coordinator, self.binding, {MissionState.WAITING_APPROVAL}
            )
            event = await session.get(MissionEvent, event_id)
            if not (
                event is not None
                and event.tenant_id == self.binding.tenant_id
                and event.mission_id == self.binding.mission_id
                and event.sequence == mission.row_version
                and event.state == MissionState.WAITING_APPROVAL
                and event.policy_decision_id is not None
            ):
                raise VerifiedDeliveryDenied("review_event_mismatch")
            row = await session.get(AuthorityDecision, event.policy_decision_id)
            now = await database_clock(session)
            if not (
                row is not None
                and row.tenant_id == self.binding.tenant_id
                and row.operation_id == self.pins.operation_id
                and row.outcome == DecisionOutcome.REQUIRE_APPROVAL
                and row.authority_epoch == self.binding.authority_epoch
                and row.approval_deadline is not None
                and now < row.approval_deadline
                and decision_record(row).action_digest == contract_digest(self.request)
                and row.binding_digest is not None
                and ActionKind.CREATE_PR in asset.approval_actions
                and self.request.target.kind in asset.approval_actions
            ):
                raise VerifiedDeliveryDenied("review_not_current")
            rows = await approval_rows(session, row.tenant_id, row.operation_id, row.binding_digest)
            if any(
                reply.status != "approved"
                or reply.decision_id != row.id
                or reply.consumed_at is not None
                or not reply.decided_at <= now < reply.expires_at
                for reply in rows
            ):
                raise VerifiedDeliveryDenied("review_rejected_or_invalid")
            if len({reply.approver_id for reply in rows}) < asset.approval_count:
                return False
            if isinstance(self.remote, PublishedRepository):
                await _require_review_receipts(session, rows)
            return True

    async def enter_delivering(self):
        """Require live action approval and reserve the actual delivery quote."""
        return await self._advance(MissionState.WAITING_APPROVAL, MissionState.DELIVERING)

    async def _advance(self, source, target):
        async with self.custody.sessions.begin() as session:
            mission, _ = await self._live(session, {source})
            return await transition_mission(
                session,
                actor=self.coordinator,
                mission_id=self.binding.mission_id,
                command=TransitionCommand(
                    operation_id=uuid5(self.pins.operation_id, f"lifecycle:{target.value}"),
                    expected_row_version=mission.row_version,
                    target=target,
                ),
                resolver=_DeliveryLifecycleGate(self),
            )

    async def settle_observed(self):
        """Charge only the exact observed effects; never retry a write."""
        async with self.custody.sessions.begin() as session:
            await self._live(session, {MissionState.DELIVERING})
            permit, hold, settlement = await self._observed_settlement(session)
        if not await self._store().record_outcome(
            permit,
            outcome=ExecutionOutcome.SUCCEEDED,
            settlement=settlement,
            result_digest=settlement.evidence_digest,
        ):
            raise VerifiedDeliveryDenied("delivery_settlement_denied")
        async with self.custody.sessions.begin() as session:
            settled = await get_budget_reservation(
                session, tenant_id=self.binding.tenant_id, reservation_id=hold.id
            )
            if settled is None or settled.settlement != settlement:
                raise VerifiedDeliveryDenied("delivery_settlement_unconfirmed")
            return settled

    async def complete_observed(self):
        """Finish delivery only when no outcome measurement is specified.

        Accounting is durable even if the subsequent transition is denied.
        Keep the allocation pending independent shutdown reconciliation.
        """
        settled = await self.settle_observed()
        if settled.status is not ReservationStatus.SETTLED:
            raise VerifiedDeliveryDenied("delivery_budget_overrun")
        async with self.custody.sessions.begin() as session:
            mission, _ = await self._live(session, {MissionState.DELIVERING})
            if mission.spec.outcome_measurement is not None:
                raise VerifiedDeliveryDenied("outcome_scheduler_required")
            result = await transition_mission(
                session,
                actor=self.coordinator,
                mission_id=self.binding.mission_id,
                command=TransitionCommand(
                    operation_id=uuid5(self.pins.operation_id, "lifecycle:completed"),
                    expected_row_version=mission.row_version,
                    target=MissionState.COMPLETED_WITHOUT_OUTCOME,
                ),
                resolver=_DeliveryLifecycleGate(self),
            )
            await request_lease_reconciliation(
                session,
                actor=self.coordinator,
                lease_id=self.binding.resource_lease_id,
                fence=self.binding.resource_lease_fence,
            )
            return result

    async def _fresh(self, session):
        material = await load_verified_candidate(
            session,
            self.custody,
            self.coordinator,
            self.binding,
            self.registry,
            self.verifier,
            self.runner,
        )
        if (
            material != self.material
            or await _repository(session, self.binding, self.remote) != self.pins.repository
        ):
            raise VerifiedDeliveryDenied("delivery_pins_changed")
        return material

    async def _live(self, session, states=_STATES):
        mission, lease, asset = await _current(session, self.coordinator, self.binding, states)
        if (
            mission.checkpoint is None
            or mission.checkpoint.digest != self.material.checkpoint_digest
            or mission.spec.target != self.pins.target
            or mission.verified_artifact_digest != self.pins.artifact_digest
            or mission.candidate_artifact_digest != self.pins.artifact_digest
            or (
                isinstance(self.remote, PublishedRepository)
                and (
                    self.remote.repository_id != self.pins.repository_id
                    or not self.remote.eligible(mission, asset)
                    or self.remote.publish != (self.request.target.kind is ActionKind.PUBLISH_DRAFT)
                )
            )
            or ActionKind.CREATE_PR not in asset.approval_actions
            or await _repository(session, self.binding, self.remote) != self.pins.repository
        ):
            raise VerifiedDeliveryDenied("delivery_pins_changed")
        return mission, lease

    @property
    def _intent_id(self):
        return uuid5(self.pins.operation_id, "local-git-started")

    @property
    def _observed_id(self):
        return uuid5(self.pins.operation_id, "local-git-observed")

    async def resolve(self, session, *, request, phase):
        """Actual gateway facts; budget availability is resolved by its DB store."""
        try:
            if request != self.request or phase not in {"evaluate", "authorize", "claim"}:
                return None
            await self._fresh(session)
            mission, lease = await self._live(session)
            if await session.get(AuditEvent, self._intent_id) is not None:
                return None
            if isinstance(self.remote, DisposableGitRemote) and not await self.remote.absent(
                self.pins, self.material.head
            ):
                return None
            now = await database_clock(session)
            deadline = min(lease.expires_at, _hard_deadline(mission, lease))
            if now + timedelta(seconds=_QUOTE.seconds) >= deadline:
                return None
            # The lifecycle gate already reserved this exact action. Permit
            # validity must never outlive that pre-existing reservation.
            hold = await self._reservation(session)
            if hold is not None:
                if hold.status != ReservationStatus.RESERVED or now >= hold.expires_at:
                    return None
                deadline = min(deadline, hold.expires_at)
            return RuntimeFacts(
                request_digest=contract_digest(self.request),
                args_digest=contract_digest(self.pins),
                observed_at=now,
                expires_at=min(now + timedelta(seconds=20), deadline),
                risk=RiskClass.R1,
                tool_args_validated=True,
                canonical_paths_verified=True,
                sandbox_attested=True,
                data_policy_allowed=True,
                lease_available=True,
                # One operation per mission; remote preflight failures never retry the write.
                rate_available=True,
                evidence_ready=True,
                reservation=_QUOTE,
            )
        except Exception:
            return None

    async def _reservation(self, session):
        return await session.scalar(
            select(BudgetReservation)
            .where(
                BudgetReservation.tenant_id == self.binding.tenant_id,
                BudgetReservation.operation_id == self.pins.operation_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    async def _ledger_clear(self, session):
        """No unresolved/overrun budget or permit may be hidden by completion."""
        pending_hold = await session.scalar(
            select(BudgetReservation.id)
            .where(
                BudgetReservation.tenant_id == self.binding.tenant_id,
                BudgetReservation.mission_id == self.binding.mission_id,
                BudgetReservation.status.not_in(
                    (ReservationStatus.SETTLED, ReservationStatus.RELEASED)
                ),
            )
            .limit(1)
        )
        pending_permit = await session.scalar(
            select(AuthorityPermit.id)
            .where(
                AuthorityPermit.tenant_id == self.binding.tenant_id,
                AuthorityPermit.mission_id == self.binding.mission_id,
                AuthorityPermit.state.not_in(("settled", "revoked")),
            )
            .limit(1)
        )
        return pending_hold is None and pending_permit is None

    async def _intent(self, session):
        return await session.scalar(
            select(PRDeliveryIntent)
            .where(
                PRDeliveryIntent.operation_id == self.pins.operation_id,
                PRDeliveryIntent.tenant_id == self.binding.tenant_id,
                PRDeliveryIntent.mission_id == self.binding.mission_id,
                PRDeliveryIntent.principal_id == self.binding.principal.id,
            )
            .with_for_update()
        )

    async def _permit(self, session, intent):
        return await session.scalar(
            select(AuthorityPermit)
            .where(
                AuthorityPermit.id == intent.permit_id,
                AuthorityPermit.tenant_id == self.binding.tenant_id,
                AuthorityPermit.mission_id == self.binding.mission_id,
                AuthorityPermit.operation_id == self.pins.operation_id,
            )
            .with_for_update()
        )

    def _audit_details(self, permit):
        return {
            "binding_digest": contract_digest(self.binding),
            "pins": contract_digest(self.pins),
            "request": contract_digest(self.request),
            "provenance": self.material.head.provenance_digest,
            "remote_id": str(
                self.remote.repository_id
                if isinstance(self.remote, PublishedRepository)
                else self.remote.id
            ),
            "head": self.material.head.oid,
            "base": self.material.head.base,
            "permit_id": str(permit.id),
            "budget_reservation_id": str(permit.budget_reservation_id),
            "lease_id": str(self.binding.resource_lease_id),
            "fence": self.binding.resource_lease_fence,
        }

    def _audit_action(self, observed):
        adapter = "github_branch" if isinstance(self.remote, PublishedRepository) else "local_git"
        return f"delivery.{adapter}.{'observed' if observed else 'started'}"

    def _matches_audit(self, row, permit, *, observed=False):
        if row is None:
            return False
        details = self._audit_details(permit)
        if observed:
            digest = row.details.get("observation")
            if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                return False
            details = {**details, "observation": digest}
        return (
            row.id == (self._observed_id if observed else self._intent_id)
            and row.tenant_id == self.binding.tenant_id
            and row.correlation_id == self.pins.operation_id
            and row.resource_id == str(self.binding.mission_id)
            and row.actor == f"{self.binding.principal.type.value}:{self.binding.principal.id}"
            and row.action == self._audit_action(observed)
            and row.outcome == ("observed" if observed else "started")
            and row.details == details
        )

    async def _claimed(self, session):
        """Actual exact live claimed permit + consumed approval + budget hold."""
        global_row, local = await lock_authority(session, self.binding.tenant_id)
        mission, lease = await self._live(session, {MissionState.DELIVERING})
        intent = await self._intent(session)
        if not (
            intent is not None
            and intent.state == DeliveryState.PREPARED
            and intent.plan_version == self.binding.plan_version
            and intent.pin_digest == contract_digest(self.pins)
            and PRDeliveryPins.model_validate(intent.pins) == self.pins
            and intent.request_digest == contract_digest(self.request)
        ):
            raise VerifiedDeliveryDenied("prepared_pr_intent_required")
        row = await self._permit(session, intent)
        if row is None or row.state != "claimed":
            raise VerifiedDeliveryDenied("claimed_pr_permit_required")
        permit = ActionPermit.model_validate(row.permit)
        decision_row = await session.get(AuthorityDecision, row.decision_id)
        decision = PolicyDecision.model_validate(decision_row.decision) if decision_row else None
        if not (
            row.digest == contract_digest(permit)
            and row.id == permit.permit_id
            and row.authority_epoch
            == effective_epoch(global_row, local)
            == self.binding.authority_epoch
            and GatewayAuthorizer._matches_request(self.request, permit)
            and decision_row is not None
            and decision_row.tenant_id == self.binding.tenant_id
            and decision_row.operation_id == self.pins.operation_id
            and decision is not None
            and decision.outcome == DecisionOutcome.ALLOW
            and decision.binding == permit.binding
            and decision.decision_id == permit.decision_id
            and decision.principal == self.binding.principal
            and decision.action_digest == contract_digest(self.request)
            and decision.approval_ids
        ):
            raise VerifiedDeliveryDenied("claimed_pr_permit_required")
        approvals = tuple(
            await session.scalars(
                select(AuthorityApproval).where(
                    AuthorityApproval.tenant_id == self.binding.tenant_id,
                    AuthorityApproval.operation_id == self.pins.operation_id,
                    AuthorityApproval.id.in_(decision.approval_ids),
                    AuthorityApproval.consumed_by == row.id,
                    AuthorityApproval.status == "approved",
                    AuthorityApproval.binding_digest == contract_digest(permit.binding),
                )
            )
        )
        hold = await get_budget_reservation(
            session,
            tenant_id=self.binding.tenant_id,
            reservation_id=row.budget_reservation_id,
        )
        now = await database_clock(session)
        if not (
            len(approvals) == len(decision.approval_ids)
            and all(
                approval.consumed_at is not None
                and approval.decided_at <= approval.consumed_at <= now < approval.expires_at
                for approval in approvals
            )
            and hold is not None
            and hold.status == ReservationStatus.STARTED
            and hold.claim_id == row.id
            and hold.operation_id == self.pins.operation_id
            and hold.mission_id == self.binding.mission_id
            and hold.goal_id == self.binding.goal_id
            and hold.goal_version == self.binding.goal_version
            and hold.action_digest == contract_digest(self.request)
            and hold.amount == _QUOTE
            and hold.started_at is not None
            and hold.month_start == utc_month_start(now)
        ):
            raise VerifiedDeliveryDenied("delivery_budget_or_approval_missing")
        if isinstance(self.remote, PublishedRepository):
            await _require_review_receipts(session, approvals)
        deadline = min(
            hold.expires_at,
            hold.started_at + timedelta(seconds=hold.amount.seconds),
            lease.expires_at,
            _hard_deadline(mission, lease),
            *(approval.expires_at for approval in approvals),
        )
        if now >= deadline:
            raise VerifiedDeliveryDenied("delivery_window_expired")
        return row, deadline

    def _audit(self, permit, *, observation=None):
        observed = observation is not None
        details = self._audit_details(permit)
        if observed:
            details["observation"] = observation
        return AuditEvent(
            id=self._observed_id if observed else self._intent_id,
            tenant_id=self.binding.tenant_id,
            actor=f"{self.binding.principal.type.value}:{self.binding.principal.id}",
            action=self._audit_action(observed),
            resource_type="mission",
            resource_id=str(self.binding.mission_id),
            outcome="observed" if observed else "started",
            correlation_id=self.pins.operation_id,
            details=details,
        )

    async def _observe(self):
        if isinstance(self.remote, PublishedRepository):
            return digest_tool_arguments(
                {"kind": "github_branch_v1", "pins": contract_digest(self.pins)}
            )
        return await self.remote.observe(self.pins, self.material.head, self.material.candidate)

    async def _observed_settlement(self, session):
        """Rebuild the charge from immutable intent, observed audit and Git bytes.

        Do not accept a caller-supplied PR number, duration, success flag or
        settlement. The observation timestamp is durable and deterministic on
        replay; delays in reconciliation are conservatively included.
        """
        intent = await self._intent(session)
        if not (
            intent is not None
            and intent.state == DeliveryState.OBSERVED
            and intent.plan_version == self.binding.plan_version
            and intent.pin_digest == contract_digest(self.pins)
            and PRDeliveryPins.model_validate(intent.pins) == self.pins
            and intent.request_digest == contract_digest(self.request)
            and intent.remote_number is not None
            and intent.remote_number > 0
            and re.fullmatch(r"sha256:[0-9a-f]{64}", intent.evidence_digest or "")
        ):
            raise VerifiedDeliveryDenied("observed_pr_intent_required")
        row = await self._permit(session, intent)
        if row is None or row.state not in {"claimed", "cancel_requested", "settled"}:
            raise VerifiedDeliveryDenied("delivery_permit_missing")
        permit = ActionPermit.model_validate(row.permit)
        decision_row = await session.get(AuthorityDecision, row.decision_id)
        decision = PolicyDecision.model_validate(decision_row.decision) if decision_row else None
        hold = await get_budget_reservation(
            session, tenant_id=self.binding.tenant_id, reservation_id=row.budget_reservation_id
        )
        if not (
            row.id == permit.permit_id
            and row.digest == contract_digest(permit)
            and row.authority_epoch == self.binding.authority_epoch
            and GatewayAuthorizer._matches_request(self.request, permit)
            and decision_row is not None
            and decision_row.tenant_id == self.binding.tenant_id
            and decision_row.operation_id == self.pins.operation_id
            and decision is not None
            and decision.decision_id == permit.decision_id
            and decision.binding == permit.binding
            and decision.principal == self.binding.principal
            and decision.outcome == DecisionOutcome.ALLOW
            and decision.action_digest == contract_digest(self.request)
            and decision.approval_ids
            and hold is not None
            and hold.status
            in {ReservationStatus.STARTED, ReservationStatus.SETTLED, ReservationStatus.OVERRUN}
            and hold.claim_id == row.id
            and hold.operation_id == self.pins.operation_id
            and hold.mission_id == self.binding.mission_id
            and hold.goal_id == self.binding.goal_id
            and hold.goal_version == self.binding.goal_version
            and hold.action_digest == contract_digest(self.request)
            and hold.amount == _QUOTE
            and hold.started_at is not None
            and intent.created_at <= hold.started_at <= intent.updated_at
        ):
            raise VerifiedDeliveryDenied("delivery_settlement_binding_mismatch")
        if isinstance(self.remote, PublishedRepository) and not self.remote.publish:
            provenance = {"kind": "published_github_draft_v1", "head": self.material.head.oid}
        else:
            started = await session.get(AuditEvent, self._intent_id)
            observed = await session.get(AuditEvent, self._observed_id)
            if not self._matches_audit(started, row) or not self._matches_audit(
                observed, row, observed=True
            ):
                raise VerifiedDeliveryDenied("publication_evidence_missing")
            if await self._observe() != observed.details["observation"]:
                raise VerifiedDeliveryDenied("publication_evidence_mismatch")
            provenance = {
                "kind": "github_branch_delivery_v1"
                if isinstance(self.remote, PublishedRepository)
                else "local_fixture_delivery_settlement_v1",
                "github_branch"
                if isinstance(self.remote, PublishedRepository)
                else "local_git": observed.details["observation"],
            }
        records = tuple(
            await session.scalars(
                select(AuditEvent)
                .where(
                    AuditEvent.tenant_id == self.binding.tenant_id,
                    AuditEvent.correlation_id == self.pins.operation_id,
                    AuditEvent.action == "delivery.pr.observed",
                )
                .limit(2)
            )
        )
        expected = {
            "mission_id": str(self.binding.mission_id),
            "permit_id": str(row.id),
            "pin_digest": intent.pin_digest,
            "request_digest": intent.request_digest,
            "remote_number": intent.remote_number,
            "evidence_digest": intent.evidence_digest,
            "source": "github_rest_pull_list",
        }
        if not (
            len(records) == 1
            and records[0].actor
            == f"{self.binding.principal.type.value}:{self.binding.principal.id}"
            and records[0].resource_type == "governance"
            and records[0].resource_id == str(self.pins.operation_id)
            and records[0].outcome == "recorded"
            and records[0].details == expected
        ):
            raise VerifiedDeliveryDenied("pr_observation_audit_missing")
        evidence = digest_tool_arguments(
            {
                **provenance,
                "pins": intent.pin_digest,
                "permit": row.digest,
                "reservation_id": str(hold.id),
                "pr_observation": intent.evidence_digest,
                "pr_audit_id": str(records[0].id),
                "observed_at": intent.updated_at.isoformat(),
            }
        )
        settlement = BudgetSettlement(
            actual=BudgetUnits(
                cost_microusd=0,
                requests=2,
                steps=2,
                seconds=max(1, math.ceil((intent.updated_at - hold.started_at).total_seconds())),
            ),
            cost_measured=True,
            evidence_digest=evidence,
        )
        if row.state == "settled" and (
            row.outcome != ExecutionOutcome.SUCCEEDED
            or row.result_digest != evidence
            or hold.settlement != settlement
        ):
            raise VerifiedDeliveryDenied("delivery_settlement_conflict")
        return permit, hold, settlement

    async def publish_github_branch(self, remote, push):
        if not (
            isinstance(self.remote, PublishedRepository)
            and self.remote.publish
            and self.request.target.kind is ActionKind.PUBLISH_DRAFT
            and remote.pins == self.pins
        ):
            raise VerifiedDeliveryDenied("branch_publication_not_installed")
        await remote.preflight_publication()
        async with self.custody.sessions.begin() as session:
            permit, _ = await self._claimed(session)
            await self._fresh(session)
            if await session.get(AuditEvent, self._intent_id) is not None:
                raise VerifiedDeliveryDenied("branch_publication_already_started")
            session.add(self._audit(permit))
        async with self.custody.sessions.begin() as session:
            permit, deadline = await self._claimed(session)
            started = await session.get(AuditEvent, self._intent_id)
            if not self._matches_audit(started, permit) or await session.get(
                AuditEvent, self._observed_id
            ):
                raise VerifiedDeliveryDenied("branch_publication_intent_mismatch")
            loop = asyncio.get_running_loop()
            stop_at = loop.time() + (deadline - await database_clock(session)).total_seconds()
        if stop_at <= loop.time():
            raise VerifiedDeliveryDenied("delivery_window_expired")
        async with asyncio.timeout_at(stop_at):
            await push()
            await remote.preflight()
        async with self.custody.sessions.begin() as session:
            permit, _ = await self._claimed(session)
            session.add(self._audit(permit, observation=await self._observe()))

    async def publish_for_claimed_intent(self):
        """Called only by controlled PR preflight, after actual gateway claim.

        Commit a one-use Git intent first. A subsequent invocation with an
        existing intent can read/record exact evidence, but never repeat CAS.
        Hold the current tenant authority lock during the bounded local CAS.
        """
        if not isinstance(self.remote, DisposableGitRemote):
            raise VerifiedDeliveryDenied("local_publication_only")
        async with self.custody.sessions.begin() as session:
            permit, _ = await self._claimed(session)
            await self._fresh(session)
            started = await session.get(AuditEvent, self._intent_id)
            new = started is None
            if new:
                if not await self.remote.absent(self.pins, self.material.head):
                    raise VerifiedDeliveryDenied("local_branch_not_absent")
                session.add(self._audit(permit))
            elif not self._matches_audit(started, permit):
                raise VerifiedDeliveryDenied("local_publish_intent_mismatch")
        async with self.custody.sessions.begin() as session:
            permit, deadline = await self._claimed(session)
            started = await session.get(AuditEvent, self._intent_id)
            if not self._matches_audit(started, permit):
                raise VerifiedDeliveryDenied("local_publish_intent_mismatch")
            previous = await session.get(AuditEvent, self._observed_id)
            remaining = (deadline - await database_clock(session)).total_seconds()
            if remaining <= 0:
                raise VerifiedDeliveryDenied("delivery_window_expired")
            # No external transport. Time out/cancel safely, leaving intent
            # durable. A missing ref after loss never grants a second CAS.
            async with asyncio.timeout(min(8.0, remaining)):
                if new and previous is None:
                    try:
                        await self.remote.publish(self.pins, self.material.head)
                    except Exception:
                        # The local Git transaction may already have committed.
                        pass
                observation = await self._observe()
            if not observation:
                raise VerifiedDeliveryDenied("local_publication_unconfirmed")
            if previous is None:
                session.add(self._audit(permit, observation=observation))
            elif (
                not self._matches_audit(previous, permit, observed=True)
                or previous.details.get("observation") != observation
            ):
                raise VerifiedDeliveryDenied("local_publication_evidence_mismatch")
            return observation

    async def current(self, session):
        """Gateway lease fence; once claimed require actual published ref proof."""
        try:
            await self._live(session)
            intent = await self._intent(session)
            if intent is None:
                return True
            permit = await self._permit(session, intent)
            if permit is None:
                return False
            if permit.state == "issued":
                return True
            if permit.state != "claimed":
                return False
            if intent.state != DeliveryState.PREPARED:
                return False
            permit, _ = await self._claimed(session)
            if isinstance(self.remote, PublishedRepository) and not self.remote.publish:
                return True
            started = await session.get(AuditEvent, self._intent_id)
            observed = await session.get(AuditEvent, self._observed_id)
            if not self._matches_audit(started, permit) or not self._matches_audit(
                observed, permit, observed=True
            ):
                return False
            # Ref and immutable object identity are rechecked immediately before
            # the PR boundary; a base/head move fences the request.
            return await self._observe() == observed.details.get("observation")
        except Exception:
            return False


@dataclass(frozen=True, slots=True)
class _ReservedBudgetReference:
    # The gateway's budget-only helper accepts the reservation ID; this is
    # deliberately not an authority permit or a claim grant.
    budget_reservation_id: UUID


class _LocalDeliveryAuthorizationStore(PostgresAuthorizationStore):
    """Reuse the exact lifecycle reservation without double counting capacity.

    The inherited gateway still mints and claims the real one-use permit,
    checks all policy/approval bindings and idempotently reserves the same
    request. PRDeliveryService's ordinary claim path uses the persisted permit.
    """

    async def commit_authorization(self, request, state, decision, permit):
        if decision.outcome is DecisionOutcome.REQUIRE_APPROVAL:
            return False
        return await super().commit_authorization(request, state, decision, permit)

    async def _budget_available(self, session, mission, request, now, *, permit_row):
        if permit_row is not None or mission.state is not MissionState.DELIVERING:
            return await super()._budget_available(
                session, mission, request, now, permit_row=permit_row
            )
        runtime = self._resolver
        hold = await runtime._reservation(session)
        if not (
            hold is not None
            and hold.request_digest == _request_digest(request)
            and hold.status == ReservationStatus.RESERVED
            and hold.claim_id is None
            and hold.month_start == utc_month_start(now)
            and now < hold.expires_at
            and request.amount == _QUOTE
            and request.operation_id == runtime.pins.operation_id
            and all(getattr(hold, f"hold_{unit}") == getattr(_QUOTE, unit) for unit in UNIT_FIELDS)
        ):
            return False
        await _locked_accounts(session, hold)
        return await super()._budget_available(
            session, mission, request, now, permit_row=_ReservedBudgetReference(hold.id)
        )


@dataclass(frozen=True, slots=True)
class _DeliveryLifecycleGate:
    runtime: LocalVerifiedDelivery

    async def resolve(self, session, *, context, mission, command):
        runtime = self.runtime
        if not (
            isinstance(command, TransitionCommand)
            and context.operation is MissionOperation.TRANSITION
            and context.actor == runtime.coordinator
            and context.mission_id == runtime.binding.mission_id
            and context.target_state == command.target
            and context.row_version == command.expected_row_version == mission.row_version
        ):
            return None
        live, lease = await runtime._live(session, {mission.state})
        if live != mission:
            return None
        target = command.target
        if target is MissionState.COMPLETED_WITHOUT_OUTCOME:
            if (
                mission.state is not MissionState.DELIVERING
                or mission.spec.outcome_measurement is not None
                or command.operation_id != uuid5(runtime.pins.operation_id, "lifecycle:completed")
                or not await runtime._ledger_clear(session)
            ):
                return None
            permit, hold, settlement = await runtime._observed_settlement(session)
            if hold.status is not ReservationStatus.SETTLED or hold.settlement != settlement:
                return None
            now = await database_clock(session)
            return TrustedGateFacts(
                gate_id=uuid4(),
                context_digest=context.digest,
                observed_at=now,
                expires_at=min(lease.expires_at, now + timedelta(seconds=20)),
                checks=(
                    GateCheck.ACTOR_AUTHORIZED,
                    GateCheck.DELIVERY_OBSERVED,
                    GateCheck.BUDGET_SETTLED,
                    GateCheck.EXTERNAL_RECONCILED,
                    GateCheck.OUTCOME_UNAVAILABLE,
                    GateCheck.WITHIN_BUDGET,
                ),
                evidence_digest=settlement.evidence_digest,
                policy_decision_id=permit.decision_id,
                artifact_digest=runtime.pins.artifact_digest,
            )
        source = {
            MissionState.WAITING_APPROVAL: MissionState.READY_TO_DELIVER,
            MissionState.DELIVERING: MissionState.WAITING_APPROVAL,
        }.get(target)
        if (
            source is None
            or mission.state is not source
            or command.operation_id != uuid5(runtime.pins.operation_id, f"lifecycle:{target.value}")
            or not await runtime._ledger_clear(session)
            or await runtime._reservation(session) is not None
            or await session.scalar(
                select(PRDeliveryIntent.operation_id)
                .where(
                    PRDeliveryIntent.tenant_id == runtime.binding.tenant_id,
                    PRDeliveryIntent.mission_id == runtime.binding.mission_id,
                )
                .limit(1)
            )
            is not None
        ):
            return None
        resolved = await runtime._store()._resolve(session, runtime.request, "evaluate")
        if resolved is None or resolved.mission_state is not source:
            return None
        now = await database_clock(session)
        decision = evaluate_action(runtime.request, resolved.state, now=now)
        if decision.binding is None or decision.authority_epoch != runtime.binding.authority_epoch:
            return None
        if (
            target is MissionState.WAITING_APPROVAL
            and decision.outcome is not DecisionOutcome.REQUIRE_APPROVAL
        ):
            return None
        pending = await session.scalar(
            select(AuthorityDecision)
            .where(
                AuthorityDecision.tenant_id == runtime.binding.tenant_id,
                AuthorityDecision.mission_id == runtime.binding.mission_id,
                AuthorityDecision.operation_id == runtime.pins.operation_id,
                AuthorityDecision.binding_digest == contract_digest(decision.binding),
                AuthorityDecision.outcome == DecisionOutcome.REQUIRE_APPROVAL,
                AuthorityDecision.approval_deadline.is_not(None),
            )
            .order_by(AuthorityDecision.approval_deadline, AuthorityDecision.id)
            .limit(1)
        )
        if pending is None:
            if target is not MissionState.WAITING_APPROVAL:
                return None
            pending_id = decision.decision_id
            latest = _hard_deadline(mission, lease)
            if isinstance(runtime.remote, PublishedRepository):
                latest -= timedelta(seconds=_QUOTE.seconds)
            approval_deadline = min(now + APPROVAL_WINDOW, latest)
            if approval_deadline <= now:
                return None
            await persist_decision(
                session,
                decision,
                operation_id=runtime.pins.operation_id,
                approval_deadline=approval_deadline,
            )
        else:
            if (
                now >= pending.approval_deadline
                or decision_record(pending).binding != decision.binding
            ):
                return None
            pending_id = pending.id
            approval_deadline = pending.approval_deadline
        deadline = min(lease.expires_at, resolved.state.snapshot.valid_until, approval_deadline)
        evidence = {
            "kind": "published_github_draft_gate_v1"
            if isinstance(runtime.remote, PublishedRepository)
            else "local_fixture_delivery_gate_v1",
            "pins": contract_digest(runtime.pins),
            "checkpoint": runtime.material.checkpoint_digest,
            "verification": runtime.material.verification_digest,
            "pending_decision": str(pending_id),
        }
        checks = [GateCheck.ACTOR_AUTHORIZED, GateCheck.CURRENT_AUTHORITY]
        if target is MissionState.WAITING_APPROVAL:
            decision_id = pending_id
            checks.append(GateCheck.APPROVAL_REQUIRED)
        else:
            if (
                decision.outcome is not DecisionOutcome.ALLOW
                or not decision.approval_ids
                or decision.expires_at is None
            ):
                return None
            hold = await reserve_budget(session, resolved.reservation)
            if hold.status is not ReservationStatus.RESERVED or hold.amount != _QUOTE:
                return None
            await persist_decision(session, decision, operation_id=runtime.pins.operation_id)
            decision_id = decision.decision_id
            deadline = min(deadline, hold.expires_at, decision.expires_at)
            evidence.update(
                {
                    "approval_ids": sorted(str(item) for item in decision.approval_ids),
                    "allow_decision": str(decision_id),
                    "reservation_id": str(hold.id),
                }
            )
            checks.extend(
                (
                    GateCheck.DELIVERY_AUTHORIZED,
                    GateCheck.APPROVAL_GRANTED,
                    GateCheck.BUDGET_RESERVED,
                    GateCheck.EXTERNAL_RECONCILED,
                    GateCheck.WITHIN_BUDGET,
                    GateCheck.FILE_SCOPE_VERIFIED,
                )
            )
        now = await database_clock(session)
        if now >= deadline:
            return None
        return TrustedGateFacts(
            gate_id=uuid4(),
            context_digest=context.digest,
            observed_at=now,
            expires_at=min(deadline, now + timedelta(seconds=20)),
            checks=tuple(checks),
            evidence_digest=digest_tool_arguments(evidence),
            policy_decision_id=decision_id,
            artifact_digest=runtime.pins.artifact_digest,
            warrant=mission.warrant,
        )
