"""Mission proposal, immutable lifecycle, evidence and checkpoint contracts.

These are data contracts, not grants. A MissionSpec contains requested scope;
trusted policy and verification services alone supply transition attestations.
"""

import re
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, StringConstraints, model_validator

from aeo_contracts.governance import (
    ActionKind,
    CommitSHA,
    Digest,
    Environment,
    FrozenContract,
    PolicyDecision,
    Principal,
    Warrant,
    contract_digest,
)

Positive = Annotated[int, Field(strict=True, ge=1, le=2**31 - 1)]
Counter = Annotated[int, Field(strict=True, ge=0, le=10**15)]
Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,119}$")]
RefName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_./-]{1,240}$")]
NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]


class MissionType(StrEnum):
    INVESTIGATE = "INVESTIGATE"
    REPAIR = "REPAIR"
    INVESTIGATE_AND_REPAIR = "INVESTIGATE_AND_REPAIR"
    IMPLEMENT = "IMPLEMENT"
    REFACTOR = "REFACTOR"
    INTEGRATE = "INTEGRATE"
    DATA_TRANSFORM = "DATA_TRANSFORM"
    INFRA_CHANGE = "INFRA_CHANGE"
    VERIFY = "VERIFY"
    DOCUMENT = "DOCUMENT"
    CAPABILITY_EXPERIMENT = "CAPABILITY_EXPERIMENT"


class MissionState(StrEnum):
    PROPOSED = "PROPOSED"
    ELIGIBILITY_CHECK = "ELIGIBILITY_CHECK"
    REJECTED = "REJECTED"
    NEEDS_EVIDENCE = "NEEDS_EVIDENCE"
    APPROVED = "APPROVED"
    RESERVING = "RESERVING"
    PLANNING = "PLANNING"
    WAITING_INPUT = "WAITING_INPUT"
    EXECUTING = "EXECUTING"
    VERIFYING = "VERIFYING"
    BLOCKED = "BLOCKED"
    TIMED_OUT = "TIMED_OUT"
    REPAIRING = "REPAIRING"
    READY_TO_DELIVER = "READY_TO_DELIVER"
    FAILED = "FAILED"
    WAITING_APPROVAL = "WAITING_APPROVAL"
    DELIVERING = "DELIVERING"
    EXPIRED = "EXPIRED"
    PENDING_OUTCOME = "PENDING_OUTCOME"
    COMPLETED_WITHOUT_OUTCOME = "COMPLETED_WITHOUT_OUTCOME"
    FAILED_DELIVERY = "FAILED_DELIVERY"
    OUTCOME_VERIFIED = "OUTCOME_VERIFIED"
    OUTCOME_INCONCLUSIVE = "OUTCOME_INCONCLUSIVE"
    OUTCOME_NEGATIVE = "OUTCOME_NEGATIVE"
    CANCEL_REQUESTED = "CANCEL_REQUESTED"
    COMPENSATING = "COMPENSATING"
    CANCELLED = "CANCELLED"


TERMINAL_STATES = frozenset(
    {
        MissionState.REJECTED,
        MissionState.TIMED_OUT,
        MissionState.FAILED,
        MissionState.EXPIRED,
        MissionState.COMPLETED_WITHOUT_OUTCOME,
        MissionState.FAILED_DELIVERY,
        MissionState.OUTCOME_VERIFIED,
        MissionState.OUTCOME_INCONCLUSIVE,
        MissionState.OUTCOME_NEGATIVE,
        MissionState.CANCELLED,
    }
)


class MissionTarget(FrozenContract):
    asset_id: UUID
    base_commit: CommitSHA
    base_branch: RefName
    branch: RefName | None = None
    environment: Literal[Environment.SANDBOX] = Environment.SANDBOX

    @model_validator(mode="after")
    def valid_refs(self):
        for ref in (self.base_branch, self.branch):
            if ref is not None and (
                ".." in ref
                or ref.startswith("-")
                or ref.endswith(".")
                or any(
                    not item or item.startswith(".") or item.lower().endswith(".lock")
                    for item in ref.split("/")
                )
            ):
                raise ValueError("invalid Git branch")
        if self.branch == self.base_branch:
            raise ValueError("working branch cannot be base branch")
        return self


class AcceptanceKind(StrEnum):
    TEST = "test"
    CONTRACT = "contract"
    ARTIFACT = "artifact"
    REVIEW = "review"
    MEASUREMENT = "measurement"


class AcceptanceCriterion(FrozenContract):
    id: Identifier
    kind: AcceptanceKind
    verifier_ref: Identifier
    required: Annotated[bool, Field(strict=True)]


class MissionResources(FrozenContract):
    max_cost_microusd: Counter
    max_steps: Positive
    max_model_requests: Positive
    max_elapsed_seconds: Positive
    max_repair_cycles: Annotated[int, Field(strict=True, ge=0, le=10)]


class MissionConstraints(FrozenContract):
    protected_paths: tuple[Annotated[str, StringConstraints(min_length=1, max_length=512)], ...] = (
        Field(max_length=100)
    )
    forbidden_actions: tuple[ActionKind, ...]
    max_changed_files: Annotated[int, Field(strict=True, ge=0, le=10000)]

    @model_validator(mode="after")
    def valid_patterns(self):
        for path in self.protected_paths:
            if (
                path.startswith("/")
                or "\\" in path
                or ":" in path
                or any(part in ("", ".", "..") for part in path.split("/"))
                or any(ord(char) < 32 for char in path)
            ):
                raise ValueError("unsafe protected path pattern")
        return self


class PermissionMode(StrEnum):
    READ_ONLY = "read_only"
    BRANCH_ONLY = "branch_only"


class MissionPermissions(FrozenContract):
    mode: PermissionMode
    requested_actions: tuple[ActionKind, ...] = Field(min_length=1, max_length=5)

    @model_validator(mode="after")
    def narrow_requested_actions(self):
        allowed = {ActionKind.READ_CODE}
        if self.mode is PermissionMode.BRANCH_ONLY:
            allowed |= {
                ActionKind.BRANCH_PATCH,
                ActionKind.RUN_TESTS,
                ActionKind.CREATE_PR,
                ActionKind.PUBLISH_DRAFT,
            }
        actions = set(self.requested_actions)
        if (
            not actions <= allowed
            or len(actions) != len(self.requested_actions)
            or (ActionKind.PUBLISH_DRAFT in actions and ActionKind.CREATE_PR not in actions)
        ):
            raise ValueError("actions outside requested permission mode")
        return self


class DeliveryKind(StrEnum):
    REPORT = "report"
    PULL_REQUEST = "pull_request"


class OutcomeMeasurement(FrozenContract):
    metric_refs: tuple[Identifier, ...] = Field(min_length=1, max_length=100)
    observation_window: Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]{0,5}[smhdw]$")]

    @model_validator(mode="after")
    def unique_metrics(self):
        if len(set(self.metric_refs)) != len(self.metric_refs):
            raise ValueError("duplicate metric reference")
        return self


class MissionSpec(FrozenContract):
    api_version: Literal["aeo/v1alpha1"] = "aeo/v1alpha1"
    kind: Literal["Mission"] = "Mission"
    id: UUID
    tenant_id: UUID
    goal_id: UUID
    goal_version: Positive
    opportunity_id: UUID | None = None
    type: MissionType
    objective: NonBlank
    target: MissionTarget
    acceptance: tuple[AcceptanceCriterion, ...] = Field(min_length=1, max_length=100)
    constraints: MissionConstraints
    resources: MissionResources
    permissions: MissionPermissions
    outcome_measurement: OutcomeMeasurement | None
    delivery: DeliveryKind
    human_contact_id: UUID

    @model_validator(mode="after")
    def consistent_proposal(self):
        if len({item.id for item in self.acceptance}) != len(self.acceptance) or not any(
            item.required for item in self.acceptance
        ):
            raise ValueError("unique acceptance criteria with at least one required")
        actions = set(self.permissions.requested_actions)
        if actions & set(self.constraints.forbidden_actions):
            raise ValueError("requested action is forbidden")
        if self.permissions.mode is PermissionMode.BRANCH_ONLY:
            if not self.target.branch or not re.fullmatch(r"aeo/.+", self.target.branch):
                raise ValueError("branch-only mission requires its own aeo branch")
        elif self.target.branch is not None or self.constraints.max_changed_files != 0:
            raise ValueError("read-only mission cannot request a writable branch")
        if self.delivery is DeliveryKind.PULL_REQUEST and ActionKind.CREATE_PR not in actions:
            raise ValueError("PR delivery requires an explicit requested PR action")
        if ActionKind.PUBLISH_DRAFT in actions and (
            self.delivery is not DeliveryKind.PULL_REQUEST or ActionKind.CREATE_PR not in actions
        ):
            raise ValueError("branch publication requires pull_request delivery and create_pr")
        return self


class EvidenceResult(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    INCONCLUSIVE = "INCONCLUSIVE"


class CriterionEvidence(FrozenContract):
    criterion_id: Identifier
    result: EvidenceResult
    evidence_digest: Digest
    tests_executed: Counter | None = None


class VerificationReport(FrozenContract):
    evidence_id: UUID
    verifier: Principal
    artifact_digest: Digest
    report_digest: Digest
    results: tuple[CriterionEvidence, ...] = Field(min_length=1, max_length=100)
    # Stable oracle/failure fingerprint, computed by trusted verifier, not model.
    failure_signature: Digest | None = None

    @model_validator(mode="after")
    def unique_results(self):
        if len({item.criterion_id for item in self.results}) != len(self.results):
            raise ValueError("duplicate criterion evidence")
        return self


class ExternalState(StrEnum):
    INTENT_RECORDED = "INTENT_RECORDED"
    UNKNOWN = "UNKNOWN"
    OBSERVED_SUCCESS = "OBSERVED_SUCCESS"
    OBSERVED_FAILURE = "OBSERVED_FAILURE"
    RECONCILED = "RECONCILED"


class ExternalEffect(FrozenContract):
    operation_id: UUID
    correlation_digest: Digest
    state: ExternalState
    outcome_digest: Digest | None = None

    @model_validator(mode="after")
    def require_observation(self):
        observed = self.state in {
            ExternalState.OBSERVED_SUCCESS,
            ExternalState.OBSERVED_FAILURE,
            ExternalState.RECONCILED,
        }
        if observed != (self.outcome_digest is not None):
            raise ValueError("observed/reconciled effect requires outcome digest")
        return self


class ArtifactRef(FrozenContract):
    id: UUID
    digest: Digest


class MissionCheckpointSpec(FrozenContract):
    plan_version: Positive
    warrant_version: Positive
    policy_version: Positive
    task_id: UUID
    step_id: Counter
    base_commit: CommitSHA
    workspace_digest: Digest
    artifact_digest: Digest | None
    artifacts: tuple[ArtifactRef, ...] = Field(max_length=100)
    external_effects: tuple[ExternalEffect, ...] = Field(max_length=100)
    consumed_steps: Counter
    consumed_model_requests: Counter
    consumed_seconds: Counter
    consumed_cost_microusd: Counter
    changed_files: Counter

    @model_validator(mode="after")
    def unique_references(self):
        if len({item.id for item in self.artifacts}) != len(self.artifacts):
            raise ValueError("duplicate artifact reference")
        if len({item.operation_id for item in self.external_effects}) != len(self.external_effects):
            raise ValueError("duplicate external operation")
        return self

    @property
    def has_unknown_effects(self) -> bool:
        return any(
            item.state in {ExternalState.INTENT_RECORDED, ExternalState.UNKNOWN}
            for item in self.external_effects
        )


class CheckpointView(FrozenContract):
    id: UUID
    sequence: Positive
    digest: Digest
    recorded_at: AwareDatetime
    checkpoint: MissionCheckpointSpec


class MissionView(FrozenContract):
    spec: MissionSpec
    current_plan_version: Positive
    row_version: Positive
    state: MissionState
    warrant: Warrant | None
    repair_failures: tuple[Digest, ...]
    candidate_artifact_digest: Digest | None
    verified_artifact_digest: Digest | None
    delivered_artifact_digest: Digest | None
    started_at: AwareDatetime | None
    execution_started_sequence: Positive | None
    checkpoint: CheckpointView | None
    created_at: AwareDatetime
    updated_at: AwareDatetime

    @property
    def repair_cycles(self) -> int:
        return len(self.repair_failures)

    @property
    def execution_succeeded(self) -> bool:
        return self.delivered_artifact_digest is not None

    @property
    def outcome_verified(self) -> bool:
        return self.state is MissionState.OUTCOME_VERIFIED


class MissionReason(StrEnum):
    NORMAL = "normal"
    POLICY_REJECTED = "policy_rejected"
    EVIDENCE_MISSING = "evidence_missing"
    INPUT_MISSING = "input_missing"
    BLOCKED = "blocked"
    TIMEOUT = "timeout"
    VERIFICATION_FAILED = "verification_failed"
    APPROVAL_REJECTED = "approval_rejected"
    APPROVAL_EXPIRED = "approval_expired"
    DELIVERY_FAILED = "delivery_failed"
    NO_OUTCOME_MEASUREMENT = "no_outcome_measurement"
    OWNER_CANCEL = "owner_cancel"
    AUTHORITY_REVOKED = "authority_revoked"
    COMPENSATION = "compensation"


class TransitionCommand(FrozenContract):
    operation_id: UUID
    expected_row_version: Positive
    target: MissionState
    reason: MissionReason = MissionReason.NORMAL


class CreateMissionCommand(FrozenContract):
    operation_id: UUID
    spec: MissionSpec


class ReviseMissionCommand(FrozenContract):
    operation_id: UUID
    expected_row_version: Positive
    spec: MissionSpec


class CheckpointCommand(FrozenContract):
    operation_id: UUID
    expected_row_version: Positive
    checkpoint: MissionCheckpointSpec


class MissionOperation(StrEnum):
    CREATE = "create"
    REVISE = "revise"
    TRANSITION = "transition"
    CHECKPOINT = "checkpoint"
    REPLAY = "replay"


class GateContext(FrozenContract):
    operation: MissionOperation
    actor: Principal
    mission_id: UUID
    tenant_id: UUID
    goal_id: UUID
    goal_version: Positive
    asset_id: UUID
    row_version: Counter
    plan_version: Positive
    spec_digest: Digest
    command_digest: Digest
    current_state: MissionState | None
    target_state: MissionState | None

    @property
    def digest(self) -> str:
        return contract_digest(self)


class GateCheck(StrEnum):
    ACTOR_AUTHORIZED = "actor_authorized"
    ELIGIBILITY_INPUTS = "eligibility_inputs"
    POLICY_REJECTED = "policy_rejected"
    EVIDENCE_MISSING = "evidence_missing"
    CURRENT_AUTHORITY = "current_authority"
    BUDGET_RESERVED = "budget_reserved"
    WITHIN_BUDGET = "within_budget"
    PLAN_VALIDATED = "plan_validated"
    INPUT_MISSING = "input_missing"
    SANDBOX_ATTESTED = "sandbox_attested"
    SAFE_TO_START = "safe_to_start"
    ARTIFACT_OBSERVED = "artifact_observed"
    FILE_SCOPE_VERIFIED = "file_scope_verified"
    BLOCKER_RECORDED = "blocker_recorded"
    TIMEOUT_OBSERVED = "timeout_observed"
    SAFE_STOP_CONFIRMED = "safe_stop_confirmed"
    VERIFICATION_COMPLETE = "verification_complete"
    REPAIR_AUTHORIZED = "repair_authorized"
    APPROVAL_REQUIRED = "approval_required"
    APPROVAL_GRANTED = "approval_granted"
    APPROVAL_REJECTED = "approval_rejected"
    APPROVAL_EXPIRED = "approval_expired"
    DELIVERY_AUTHORIZED = "delivery_authorized"
    DELIVERY_OBSERVED = "delivery_observed"
    DELIVERY_FAILED = "delivery_failed"
    BUDGET_SETTLED = "budget_settled"
    OUTCOME_SCHEDULED = "outcome_scheduled"
    OUTCOME_UNAVAILABLE = "outcome_unavailable"
    OUTCOME_VERIFIED = "outcome_verified"
    OUTCOME_INCONCLUSIVE = "outcome_inconclusive"
    OUTCOME_NEGATIVE = "outcome_negative"
    CANCEL_AUTHORIZED = "cancel_authorized"
    COMPENSATION_PLANNED = "compensation_planned"
    COMPENSATION_COMPLETE = "compensation_complete"
    CREDENTIALS_REVOKED = "credentials_revoked"
    EXTERNAL_RECONCILED = "external_reconciled"
    CHECKPOINT_VERIFIED = "checkpoint_verified"


class TrustedGateFacts(FrozenContract):
    """Return value of the trusted adapter only, never part of an API/model command."""

    gate_id: UUID
    context_digest: Digest
    observed_at: AwareDatetime
    expires_at: AwareDatetime
    checks: tuple[GateCheck, ...]
    evidence_digest: Digest
    policy_decision_id: UUID | None = None
    eligibility_decision: PolicyDecision | None = None
    warrant: Warrant | None = None
    verification: VerificationReport | None = None
    artifact_digest: Digest | None = None


class MissionMutationResult(FrozenContract):
    mission: MissionView
    event_id: UUID
    event_sequence: Positive
    replayed: bool


class MissionEventView(FrozenContract):
    id: UUID
    mission_id: UUID
    tenant_id: UUID
    sequence: Positive
    plan_version: Positive
    operation_id: UUID
    event_type: Identifier
    actor: Principal
    previous_state: MissionState | None
    state: MissionState
    reason: MissionReason
    input_digest: Digest
    payload_digest: Digest
    previous_event_id: UUID | None
    gate_id: UUID
    gate_digest: Digest
    evidence_digest: Digest
    policy_decision_id: UUID | None
    spec_digest: Digest
    warrant_digest: Digest | None
    artifact_digest: Digest | None
    verification_id: UUID | None
    verification_digest: Digest | None
    repair_failure_signature: Digest | None
    checkpoint_id: UUID | None
    recorded_at: AwareDatetime


class MissionVersionView(FrozenContract):
    version: Positive
    spec: MissionSpec
    spec_digest: Digest
    actor: Principal
    created_at: AwareDatetime
