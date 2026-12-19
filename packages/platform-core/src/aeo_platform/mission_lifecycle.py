"""Deterministic Mission Protocol lifecycle. No tool, credential or network access."""

from datetime import datetime, timedelta
from enum import StrEnum

from aeo_contracts.governance import (
    ActionKind,
    AutonomyLevel,
    DecisionOutcome,
    EligibilityRequest,
    Environment,
    PolicyPhase,
    PrincipalType,
    RiskClass,
    Warrant,
    WarrantStatus,
    contract_digest,
    is_current,
)
from aeo_contracts.missions import (
    TERMINAL_STATES,
    AcceptanceKind,
    DeliveryKind,
    EvidenceResult,
    ExternalState,
    GateCheck,
    GateContext,
    MissionCheckpointSpec,
    MissionSpec,
    MissionState,
    MissionView,
    PermissionMode,
    TrustedGateFacts,
    VerificationReport,
)
from pydantic import ValidationError


class MissionErrorCode(StrEnum):
    NOT_FOUND = "mission_not_found"
    CONFLICT = "mission_conflict"
    STALE_VERSION = "mission_stale_version"
    INVALID_SPEC = "mission_invalid_spec"
    INVALID_STATE = "mission_invalid_state"
    GATE_UNAVAILABLE = "mission_gate_unavailable"
    GATE_DENIED = "mission_gate_denied"
    WARRANT_INVALID = "mission_warrant_invalid"
    EVIDENCE_INVALID = "mission_evidence_invalid"
    REPAIR_EXHAUSTED = "mission_repair_exhausted"
    NO_PROGRESS = "mission_no_progress"
    RESOURCE_EXHAUSTED = "mission_resource_exhausted"
    CHECKPOINT_INVALID = "mission_checkpoint_invalid"
    RECONCILIATION_REQUIRED = "mission_reconciliation_required"
    GOAL_CHANGED = "mission_goal_changed"
    LEDGER_INCONSISTENT = "mission_ledger_inconsistent"


class MissionError(ValueError):
    def __init__(self, code: MissionErrorCode):
        self.code = code
        super().__init__(code.value)


S = MissionState
G = GateCheck

_EDGES = {
    S.PROPOSED: {S.ELIGIBILITY_CHECK},
    S.ELIGIBILITY_CHECK: {S.REJECTED, S.NEEDS_EVIDENCE, S.APPROVED},
    S.APPROVED: {S.RESERVING},
    S.RESERVING: {S.PLANNING},
    S.PLANNING: {S.WAITING_INPUT, S.EXECUTING},
    S.EXECUTING: {S.VERIFYING, S.BLOCKED, S.TIMED_OUT},
    S.VERIFYING: {S.REPAIRING, S.READY_TO_DELIVER, S.FAILED},
    S.REPAIRING: {S.EXECUTING},
    S.READY_TO_DELIVER: {S.WAITING_APPROVAL, S.DELIVERING},
    S.WAITING_APPROVAL: {S.DELIVERING, S.REJECTED, S.EXPIRED},
    S.DELIVERING: {S.PENDING_OUTCOME, S.COMPLETED_WITHOUT_OUTCOME, S.FAILED_DELIVERY},
    S.PENDING_OUTCOME: {S.OUTCOME_VERIFIED, S.OUTCOME_INCONCLUSIVE, S.OUTCOME_NEGATIVE},
    S.CANCEL_REQUESTED: {S.COMPENSATING},
    S.COMPENSATING: {S.CANCELLED},
}


# Exact forward edges in the canonical diagram. Paused states have no documented
# resume edge; cancellation remains available, but no arbitrary state reset.
def allowed_transition(current: MissionState, target: MissionState) -> bool:
    if target is S.CANCEL_REQUESTED:
        return current not in TERMINAL_STATES | {S.CANCEL_REQUESTED, S.COMPENSATING}
    return target in _EDGES.get(current, set())


_FORWARD_CHECKS = {
    (S.PROPOSED, S.ELIGIBILITY_CHECK): {G.ELIGIBILITY_INPUTS},
    (S.ELIGIBILITY_CHECK, S.REJECTED): {G.POLICY_REJECTED},
    (S.ELIGIBILITY_CHECK, S.NEEDS_EVIDENCE): {G.EVIDENCE_MISSING},
    (S.ELIGIBILITY_CHECK, S.APPROVED): {G.CURRENT_AUTHORITY, G.ELIGIBILITY_INPUTS},
    (S.APPROVED, S.RESERVING): {G.CURRENT_AUTHORITY},
    (S.RESERVING, S.PLANNING): {G.CURRENT_AUTHORITY, G.BUDGET_RESERVED},
    (S.PLANNING, S.WAITING_INPUT): {G.INPUT_MISSING},
    (S.PLANNING, S.EXECUTING): {
        G.CURRENT_AUTHORITY,
        G.PLAN_VALIDATED,
        G.SANDBOX_ATTESTED,
        G.BUDGET_RESERVED,
        G.SAFE_TO_START,
    },
    (S.EXECUTING, S.VERIFYING): {G.CURRENT_AUTHORITY, G.ARTIFACT_OBSERVED, G.EXTERNAL_RECONCILED},
    (S.EXECUTING, S.BLOCKED): {G.BLOCKER_RECORDED},
    (S.EXECUTING, S.TIMED_OUT): {G.TIMEOUT_OBSERVED, G.SAFE_STOP_CONFIRMED, G.EXTERNAL_RECONCILED},
    (S.VERIFYING, S.REPAIRING): {
        G.CURRENT_AUTHORITY,
        G.VERIFICATION_COMPLETE,
        G.REPAIR_AUTHORIZED,
        G.BUDGET_RESERVED,
        G.WITHIN_BUDGET,
    },
    (S.VERIFYING, S.READY_TO_DELIVER): {
        G.CURRENT_AUTHORITY,
        G.VERIFICATION_COMPLETE,
        G.EXTERNAL_RECONCILED,
        G.WITHIN_BUDGET,
        G.FILE_SCOPE_VERIFIED,
    },
    (S.VERIFYING, S.FAILED): {
        G.VERIFICATION_COMPLETE,
        G.SAFE_STOP_CONFIRMED,
        G.EXTERNAL_RECONCILED,
    },
    (S.REPAIRING, S.EXECUTING): {
        G.CURRENT_AUTHORITY,
        G.PLAN_VALIDATED,
        G.SANDBOX_ATTESTED,
        G.BUDGET_RESERVED,
        G.SAFE_TO_START,
        G.EXTERNAL_RECONCILED,
    },
    (S.READY_TO_DELIVER, S.WAITING_APPROVAL): {G.CURRENT_AUTHORITY, G.APPROVAL_REQUIRED},
    (S.READY_TO_DELIVER, S.DELIVERING): {
        G.CURRENT_AUTHORITY,
        G.DELIVERY_AUTHORIZED,
        G.BUDGET_RESERVED,
        G.EXTERNAL_RECONCILED,
        G.WITHIN_BUDGET,
        G.FILE_SCOPE_VERIFIED,
    },
    (S.WAITING_APPROVAL, S.DELIVERING): {
        G.CURRENT_AUTHORITY,
        G.DELIVERY_AUTHORIZED,
        G.APPROVAL_GRANTED,
        G.BUDGET_RESERVED,
        G.EXTERNAL_RECONCILED,
        G.WITHIN_BUDGET,
        G.FILE_SCOPE_VERIFIED,
    },
    (S.WAITING_APPROVAL, S.REJECTED): {G.APPROVAL_REJECTED, G.SAFE_STOP_CONFIRMED},
    (S.WAITING_APPROVAL, S.EXPIRED): {G.APPROVAL_EXPIRED, G.SAFE_STOP_CONFIRMED},
    (S.DELIVERING, S.PENDING_OUTCOME): {
        G.DELIVERY_OBSERVED,
        G.BUDGET_SETTLED,
        G.EXTERNAL_RECONCILED,
        G.OUTCOME_SCHEDULED,
        G.WITHIN_BUDGET,
    },
    (S.DELIVERING, S.COMPLETED_WITHOUT_OUTCOME): {
        G.DELIVERY_OBSERVED,
        G.BUDGET_SETTLED,
        G.EXTERNAL_RECONCILED,
        G.OUTCOME_UNAVAILABLE,
        G.WITHIN_BUDGET,
    },
    (S.DELIVERING, S.FAILED_DELIVERY): {
        G.DELIVERY_FAILED,
        G.BUDGET_SETTLED,
        G.EXTERNAL_RECONCILED,
        G.SAFE_STOP_CONFIRMED,
    },
    (S.PENDING_OUTCOME, S.OUTCOME_VERIFIED): {G.OUTCOME_VERIFIED},
    (S.PENDING_OUTCOME, S.OUTCOME_INCONCLUSIVE): {G.OUTCOME_INCONCLUSIVE},
    (S.PENDING_OUTCOME, S.OUTCOME_NEGATIVE): {G.OUTCOME_NEGATIVE},
    (S.CANCEL_REQUESTED, S.COMPENSATING): {
        G.SAFE_STOP_CONFIRMED,
        G.CREDENTIALS_REVOKED,
        G.COMPENSATION_PLANNED,
    },
    (S.COMPENSATING, S.CANCELLED): {
        G.SAFE_STOP_CONFIRMED,
        G.CREDENTIALS_REVOKED,
        G.COMPENSATION_COMPLETE,
        G.EXTERNAL_RECONCILED,
        G.BUDGET_SETTLED,
    },
}


def required_transition_checks(current: MissionState, target: MissionState) -> frozenset[GateCheck]:
    if not allowed_transition(current, target):
        raise MissionError(MissionErrorCode.INVALID_STATE)
    if target is S.CANCEL_REQUESTED:
        return frozenset({G.ACTOR_AUTHORIZED, G.CANCEL_AUTHORIZED})
    return frozenset(_FORWARD_CHECKS[current, target] | {G.ACTOR_AUTHORIZED})


def validate_gate(
    context: GateContext,
    facts: TrustedGateFacts | None,
    now: datetime,
    required: frozenset[GateCheck],
) -> TrustedGateFacts:
    if facts is None or not isinstance(facts, TrustedGateFacts):
        raise MissionError(MissionErrorCode.GATE_UNAVAILABLE)
    try:
        facts = TrustedGateFacts.model_validate(facts.model_dump(mode="python"))
    except ValidationError as exc:
        raise MissionError(MissionErrorCode.GATE_DENIED) from exc
    if (
        context.actor.tenant_id != context.tenant_id
        or context.actor.type not in {PrincipalType.HUMAN_USER, PrincipalType.SERVICE_WORKER}
        or context.digest != facts.context_digest
        or not (facts.observed_at <= now < facts.expires_at)
        or facts.expires_at - facts.observed_at > timedelta(seconds=60)
        or not required <= set(facts.checks)
    ):
        raise MissionError(MissionErrorCode.GATE_DENIED)
    if G.CURRENT_AUTHORITY in required and facts.policy_decision_id is None:
        raise MissionError(MissionErrorCode.GATE_DENIED)
    if facts.eligibility_decision is not None and (
        context.current_state is not S.ELIGIBILITY_CHECK
        or context.target_state not in {S.APPROVED, S.REJECTED, S.NEEDS_EVIDENCE}
        or facts.eligibility_decision.principal != context.actor
    ):
        raise MissionError(MissionErrorCode.GATE_DENIED)
    return facts


def _validate_warrant(spec: MissionSpec, version: int, warrant: Warrant, now: datetime) -> None:
    scope = warrant.scope
    requested = set(spec.permissions.requested_actions)
    read_only = spec.permissions.mode is PermissionMode.READ_ONLY
    if (
        warrant.id != spec.id
        or warrant.tenant_id != spec.tenant_id
        or warrant.goal_id != spec.goal_id
        or warrant.goal_version != spec.goal_version
        or warrant.principal.tenant_id != spec.tenant_id
        or warrant.principal.type not in {PrincipalType.AGENT_RUN, PrincipalType.SERVICE_WORKER}
        or warrant.version > 2**31 - 1
        or warrant.policy_version > 2**31 - 1
        or warrant.plan_version != version
        or warrant.status is not WarrantStatus.ACTIVE
        or not is_current(warrant.valid_from, warrant.expires_at, now)
        or scope.asset_ids != (spec.target.asset_id,)
        or set(scope.environments) != {Environment.SANDBOX}
        or not scope.actions
        or not set(scope.actions) <= requested
        or set(scope.actions) & set(warrant.forbidden_actions)
        or set(scope.base_branches) != {spec.target.base_branch}
        or scope.max_autonomy.rank > (AutonomyLevel.A0 if read_only else AutonomyLevel.A2).rank
        or scope.max_risk.rank > (RiskClass.R0 if read_only else RiskClass.R1).rank
        or warrant.base_commit != spec.target.base_commit
        or warrant.branch != spec.target.branch
        or warrant.base_branch != spec.target.base_branch
        or not set(spec.constraints.protected_paths) <= set(warrant.protected_paths)
        or not set(spec.constraints.forbidden_actions) <= set(warrant.forbidden_actions)
        or (
            spec.delivery is DeliveryKind.PULL_REQUEST and ActionKind.CREATE_PR not in scope.actions
        )
        or (
            ActionKind.PUBLISH_DRAFT in scope.actions
            and (
                spec.delivery is not DeliveryKind.PULL_REQUEST
                or ActionKind.CREATE_PR not in scope.actions
            )
        )
    ):
        raise MissionError(MissionErrorCode.WARRANT_INVALID)


def _eligibility(
    mission: MissionView, target: MissionState, facts: TrustedGateFacts, now: datetime
) -> Warrant | None:
    decision = facts.eligibility_decision
    warrant = facts.warrant
    spec = mission.spec
    expected = {
        S.APPROVED: DecisionOutcome.ALLOW,
        S.REJECTED: DecisionOutcome.DENY,
        S.NEEDS_EVIDENCE: DecisionOutcome.REQUIRE_EVIDENCE,
    }[target]
    if (
        decision is None
        or warrant is None
        or decision.phase is not PolicyPhase.ELIGIBILITY
        or decision.outcome is not expected
        or decision.tenant_id != spec.tenant_id
        or decision.goal_id != spec.goal_id
        or decision.mission_id != spec.id
        or decision.asset_id != spec.target.asset_id
        or decision.evaluated_at > now
        or decision.decision_id != facts.policy_decision_id
        or decision.principal.tenant_id != spec.tenant_id
    ):
        raise MissionError(MissionErrorCode.GATE_DENIED)
    if target is S.APPROVED:
        _validate_warrant(spec, mission.current_plan_version, warrant, now)
        if (
            decision.expires_at is None
            or now >= decision.expires_at
            or decision.policy_version != warrant.policy_version
            or decision.authority_epoch is None
        ):
            raise MissionError(MissionErrorCode.GATE_DENIED)
        proposed = warrant.model_copy(update={"status": WarrantStatus.PROPOSED})
    else:
        if warrant.status is not WarrantStatus.PROPOSED:
            raise MissionError(MissionErrorCode.WARRANT_INVALID)
        proposed = warrant
    if (
        proposed.id != spec.id
        or proposed.tenant_id != spec.tenant_id
        or proposed.goal_id != spec.goal_id
        or proposed.goal_version != spec.goal_version
        or proposed.plan_version != mission.current_plan_version
        or decision.action_digest
        != contract_digest(
            EligibilityRequest(principal=decision.principal, proposed_warrant=proposed)
        )
    ):
        raise MissionError(MissionErrorCode.GATE_DENIED)
    return warrant if target is S.APPROVED else None


def _verification(mission: MissionView, report: VerificationReport | None) -> EvidenceResult:
    if (
        report is None
        or mission.warrant is None
        or mission.candidate_artifact_digest is None
        or report.artifact_digest != mission.candidate_artifact_digest
        or report.verifier.type not in {PrincipalType.HUMAN_USER, PrincipalType.SERVICE_WORKER}
        or report.verifier.tenant_id != mission.spec.tenant_id
        or report.verifier.id == mission.warrant.principal.id
    ):
        raise MissionError(MissionErrorCode.EVIDENCE_INVALID)
    criteria = {criterion.id: criterion for criterion in mission.spec.acceptance}
    evidence = {result.criterion_id: result for result in report.results}
    if not evidence.keys() <= criteria.keys():
        raise MissionError(MissionErrorCode.EVIDENCE_INVALID)
    for result in evidence.values():
        if (
            criteria[result.criterion_id].kind is AcceptanceKind.TEST
            and result.result is EvidenceResult.PASS
            and not result.tests_executed
        ):
            raise MissionError(MissionErrorCode.EVIDENCE_INVALID)
    required = [evidence.get(item.id) for item in criteria.values() if item.required]
    if any(item is not None and item.result is EvidenceResult.FAIL for item in required):
        return EvidenceResult.FAIL
    if any(item is None or item.result is not EvidenceResult.PASS for item in required):
        return EvidenceResult.INCONCLUSIVE
    return EvidenceResult.PASS


def _require_reconciled(mission: MissionView) -> None:
    if mission.checkpoint is not None and mission.checkpoint.checkpoint.has_unknown_effects:
        raise MissionError(MissionErrorCode.RECONCILIATION_REQUIRED)


def _require_capacity(mission: MissionView, now: datetime) -> None:
    limits = mission.spec.resources
    if mission.started_at is not None and now >= mission.started_at + timedelta(
        seconds=limits.max_elapsed_seconds
    ):
        raise MissionError(MissionErrorCode.RESOURCE_EXHAUSTED)
    checkpoint = mission.checkpoint.checkpoint if mission.checkpoint else None
    if checkpoint is not None and (
        checkpoint.consumed_steps >= limits.max_steps
        or checkpoint.consumed_model_requests >= limits.max_model_requests
        or checkpoint.consumed_seconds >= limits.max_elapsed_seconds
        or checkpoint.consumed_cost_microusd > limits.max_cost_microusd
        or (
            limits.max_cost_microusd > 0
            and checkpoint.consumed_cost_microusd == limits.max_cost_microusd
        )
    ):
        raise MissionError(MissionErrorCode.RESOURCE_EXHAUSTED)


def _require_within_limits(mission: MissionView) -> None:
    limits = mission.spec.resources
    checkpoint = mission.checkpoint.checkpoint if mission.checkpoint else None
    if checkpoint is not None and (
        checkpoint.consumed_steps > limits.max_steps
        or checkpoint.consumed_model_requests > limits.max_model_requests
        or checkpoint.consumed_seconds > limits.max_elapsed_seconds
        or checkpoint.consumed_cost_microusd > limits.max_cost_microusd
        or checkpoint.changed_files > mission.spec.constraints.max_changed_files
    ):
        raise MissionError(MissionErrorCode.RESOURCE_EXHAUSTED)


def apply_transition(
    mission: MissionView,
    target: MissionState,
    facts: TrustedGateFacts,
    now: datetime,
) -> MissionView:
    """Apply a trusted, already context-validated gate to the exact graph.

    The storage service calls validate_gate before this pure transition.
    Returning EXECUTING/DELIVERING is not permission to perform a tool call.
    """
    source = mission.state
    required = required_transition_checks(source, target)
    if not required <= set(facts.checks):
        raise MissionError(MissionErrorCode.GATE_DENIED)
    updates = {"state": target}
    if source is S.ELIGIBILITY_CHECK:
        if target in {S.APPROVED, S.REJECTED, S.NEEDS_EVIDENCE}:
            updates["warrant"] = _eligibility(mission, target, facts, now)
    elif G.CURRENT_AUTHORITY in required:
        if (
            mission.warrant is None
            or facts.warrant != mission.warrant
            or facts.policy_decision_id is None
        ):
            raise MissionError(MissionErrorCode.WARRANT_INVALID)
        _validate_warrant(mission.spec, mission.current_plan_version, mission.warrant, now)

    if G.EXTERNAL_RECONCILED in required:
        _require_reconciled(mission)
    if G.WITHIN_BUDGET in required:
        _require_within_limits(mission)
    if target in {S.EXECUTING, S.REPAIRING, S.DELIVERING}:
        _require_capacity(mission, now)
        _require_reconciled(mission)
    if target is S.EXECUTING:
        if source is S.REPAIRING and mission.checkpoint is None:
            raise MissionError(MissionErrorCode.CHECKPOINT_INVALID)
        updates.update(
            started_at=mission.started_at or now,
            execution_started_sequence=mission.row_version + 1,
            candidate_artifact_digest=None,
            verified_artifact_digest=None,
        )
    if target is S.VERIFYING:
        checkpoint = mission.checkpoint.checkpoint if mission.checkpoint else None
        if (
            checkpoint is None
            or mission.execution_started_sequence is None
            or mission.checkpoint.sequence <= mission.execution_started_sequence
            or checkpoint.artifact_digest is None
            or checkpoint.artifact_digest != facts.artifact_digest
        ):
            raise MissionError(MissionErrorCode.EVIDENCE_INVALID)
        updates["candidate_artifact_digest"] = checkpoint.artifact_digest
    if source is S.VERIFYING and target in {S.REPAIRING, S.READY_TO_DELIVER, S.FAILED}:
        result = _verification(mission, facts.verification)
        if target is S.READY_TO_DELIVER:
            if (
                result is not EvidenceResult.PASS
                or mission.checkpoint is None
                or mission.checkpoint.checkpoint.artifact_digest
                != mission.candidate_artifact_digest
            ):
                raise MissionError(MissionErrorCode.EVIDENCE_INVALID)
            updates["verified_artifact_digest"] = mission.candidate_artifact_digest
        elif target is S.REPAIRING:
            if result is not EvidenceResult.FAIL or facts.verification.failure_signature is None:
                raise MissionError(MissionErrorCode.EVIDENCE_INVALID)
            if mission.repair_cycles >= mission.spec.resources.max_repair_cycles:
                raise MissionError(MissionErrorCode.REPAIR_EXHAUSTED)
            signature = facts.verification.failure_signature
            if signature in mission.repair_failures:
                raise MissionError(MissionErrorCode.NO_PROGRESS)
            updates["repair_failures"] = (*mission.repair_failures, signature)
        elif result is EvidenceResult.PASS:
            raise MissionError(MissionErrorCode.EVIDENCE_INVALID)
    if target in {
        S.WAITING_APPROVAL,
        S.DELIVERING,
        S.PENDING_OUTCOME,
        S.COMPLETED_WITHOUT_OUTCOME,
        S.FAILED_DELIVERY,
        S.OUTCOME_VERIFIED,
        S.OUTCOME_INCONCLUSIVE,
        S.OUTCOME_NEGATIVE,
    }:
        if (
            mission.verified_artifact_digest is None
            or facts.artifact_digest != mission.verified_artifact_digest
        ):
            raise MissionError(MissionErrorCode.EVIDENCE_INVALID)
        if (
            target is S.DELIVERING
            and (
                G.APPROVAL_REQUIRED in facts.checks
                or (
                    mission.warrant is not None
                    and ActionKind.PUBLISH_DRAFT in mission.warrant.scope.actions
                )
            )
            and G.APPROVAL_GRANTED not in facts.checks
        ):
            raise MissionError(MissionErrorCode.GATE_DENIED)
        if (
            mission.checkpoint is not None
            and mission.checkpoint.checkpoint.artifact_digest != mission.verified_artifact_digest
        ):
            raise MissionError(MissionErrorCode.EVIDENCE_INVALID)
    if target is S.PENDING_OUTCOME and mission.spec.outcome_measurement is None:
        raise MissionError(MissionErrorCode.INVALID_SPEC)
    if target in {S.PENDING_OUTCOME, S.COMPLETED_WITHOUT_OUTCOME}:
        updates["delivered_artifact_digest"] = mission.verified_artifact_digest
    if target in {S.OUTCOME_VERIFIED, S.OUTCOME_INCONCLUSIVE, S.OUTCOME_NEGATIVE}:
        if (
            mission.delivered_artifact_digest is None
            or facts.artifact_digest != mission.delivered_artifact_digest
        ):
            raise MissionError(MissionErrorCode.EVIDENCE_INVALID)
    return mission.model_copy(update=updates)


_CHECKPOINT_STATES = {
    S.EXECUTING,
    S.VERIFYING,
    S.REPAIRING,
    S.BLOCKED,
    S.READY_TO_DELIVER,
    S.WAITING_APPROVAL,
    S.DELIVERING,
    S.CANCEL_REQUESTED,
    S.COMPENSATING,
}
_EFFECT_TRANSITIONS = {
    ExternalState.INTENT_RECORDED: set(ExternalState),
    ExternalState.UNKNOWN: {
        ExternalState.UNKNOWN,
        ExternalState.OBSERVED_SUCCESS,
        ExternalState.OBSERVED_FAILURE,
        ExternalState.RECONCILED,
    },
    ExternalState.OBSERVED_SUCCESS: {ExternalState.OBSERVED_SUCCESS, ExternalState.RECONCILED},
    ExternalState.OBSERVED_FAILURE: {ExternalState.OBSERVED_FAILURE, ExternalState.RECONCILED},
    ExternalState.RECONCILED: {ExternalState.RECONCILED},
}


def validate_checkpoint(mission: MissionView, checkpoint: MissionCheckpointSpec) -> None:
    """Reject rewound counters, dropped effects/artifacts, changed pins and duplicate data."""
    warrant = mission.warrant
    if (
        mission.state not in _CHECKPOINT_STATES
        or warrant is None
        or checkpoint.plan_version != mission.current_plan_version
        or checkpoint.warrant_version != warrant.version
        or checkpoint.policy_version != warrant.policy_version
        or checkpoint.base_commit != mission.spec.target.base_commit
    ):
        raise MissionError(MissionErrorCode.CHECKPOINT_INVALID)
    previous = mission.checkpoint
    if previous is None:
        return
    old = previous.checkpoint
    if contract_digest(checkpoint) == previous.digest or any(
        getattr(checkpoint, field) < getattr(old, field)
        for field in (
            "step_id",
            "consumed_steps",
            "consumed_model_requests",
            "consumed_seconds",
            "consumed_cost_microusd",
        )
    ):
        raise MissionError(MissionErrorCode.CHECKPOINT_INVALID)
    artifacts = {item.id: item for item in checkpoint.artifacts}
    if any(artifacts.get(item.id) != item for item in old.artifacts):
        raise MissionError(MissionErrorCode.CHECKPOINT_INVALID)
    effects = {item.operation_id: item for item in checkpoint.external_effects}
    for prior in old.external_effects:
        current = effects.get(prior.operation_id)
        if (
            current is None
            or current.correlation_digest != prior.correlation_digest
            or current.state not in _EFFECT_TRANSITIONS[prior.state]
            or (current.state is prior.state and current.outcome_digest != prior.outcome_digest)
        ):
            raise MissionError(MissionErrorCode.CHECKPOINT_INVALID)
