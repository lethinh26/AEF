from uuid import uuid4

import pytest
from aeo_contracts.governance import (
    ActionKind,
    Principal,
    PrincipalType,
    WarrantStatus,
    contract_digest,
)
from aeo_contracts.missions import (
    TERMINAL_STATES,
    ArtifactRef,
    CheckpointView,
    EvidenceResult,
    ExternalEffect,
    ExternalState,
    GateCheck,
    MissionPermissions,
    MissionSpec,
    MissionState,
    PermissionMode,
    TransitionCommand,
)
from aeo_platform.mission_lifecycle import (
    MissionError,
    MissionErrorCode,
    allowed_transition,
    apply_transition,
    required_transition_checks,
    validate_checkpoint,
    validate_gate,
)
from mission_test_fixtures import (
    ARTIFACT,
    EVIDENCE,
    FAILURE,
    NOW,
    OTHER,
    context_for,
    facts_for,
    policy_decision,
    report,
    sample_actor,
    sample_checkpoint,
    sample_spec,
    sample_view,
    sample_warrant,
)
from pydantic import ValidationError

S = MissionState
G = GateCheck


def test_exact_canonical_graph_and_terminal_states():
    expected = {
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
    for source in S:
        destinations = expected.get(source, set()).copy()
        if source not in TERMINAL_STATES | {S.CANCEL_REQUESTED, S.COMPENSATING}:
            destinations.add(S.CANCEL_REQUESTED)
        assert {target for target in S if allowed_transition(source, target)} == destinations
    assert not allowed_transition(S.EXECUTING, S.COMPLETED_WITHOUT_OUTCOME)
    assert not allowed_transition(S.BLOCKED, S.EXECUTING)


def test_spec_is_a_proposal_and_disallows_unsafe_permission_escalation():
    spec = sample_spec()
    with pytest.raises(ValidationError):
        MissionSpec.model_validate({**spec.model_dump(), "approved": True})
    with pytest.raises(ValidationError):
        MissionPermissions(
            mode=PermissionMode.BRANCH_ONLY, requested_actions=(ActionKind.DEPLOY_PRODUCTION,)
        )
    with pytest.raises(ValidationError):
        MissionPermissions(
            mode=PermissionMode.READ_ONLY, requested_actions=(ActionKind.BRANCH_PATCH,)
        )
    with pytest.raises(ValidationError):
        MissionSpec.model_validate({**spec.model_dump(), "acceptance": ()})
    with pytest.raises(ValidationError):
        MissionSpec.model_validate(
            {**spec.model_dump(), "acceptance": (spec.acceptance[0], spec.acceptance[0])}
        )
    with pytest.raises(ValidationError):
        MissionSpec.model_validate(
            {**spec.model_dump(), "target": {**spec.target.model_dump(), "base_commit": "abc1234"}}
        )
    with pytest.raises(ValidationError):
        TransitionCommand.model_validate(
            dict(
                operation_id=uuid4(),
                expected_row_version=1,
                target="APPROVED",
                gate={"approved": True},
            )
        )


@pytest.mark.parametrize("invalid", ["missing", "stale", "wrong_binding", "missing_check", "actor"])
def test_trusted_gate_is_bound_fresh_and_complete(invalid):
    mission = sample_view(S.PLANNING)
    context = context_for(mission, S.EXECUTING)
    facts = facts_for(mission, S.EXECUTING, context=context)
    if invalid == "missing":
        facts = None
    elif invalid == "stale":
        facts = facts.model_copy(update={"expires_at": NOW})
    elif invalid == "wrong_binding":
        facts = facts.model_copy(update={"context_digest": OTHER})
    elif invalid == "missing_check":
        facts = facts.model_copy(update={"checks": (G.ACTOR_AUTHORIZED, G.CURRENT_AUTHORITY)})
    else:
        actor = context.actor.model_copy(update={"type": PrincipalType.AGENT_RUN})
        context = context.model_copy(update={"actor": actor})
        facts = facts.model_copy(update={"context_digest": context.digest})
    with pytest.raises(MissionError) as exc:
        validate_gate(context, facts, NOW, required_transition_checks(S.PLANNING, S.EXECUTING))
    assert exc.value.code in {MissionErrorCode.GATE_UNAVAILABLE, MissionErrorCode.GATE_DENIED}


def test_real_governance_decision_required_to_activate_exact_warrant():
    mission = sample_view(S.ELIGIBILITY_CHECK)
    warrant = sample_warrant(mission.spec)
    decision = policy_decision(mission.spec, sample_actor(mission.spec), warrant)
    facts = facts_for(
        mission,
        S.APPROVED,
        warrant=warrant,
        eligibility_decision=decision,
        policy_decision_id=decision.decision_id,
    )
    approved = apply_transition(mission, S.APPROVED, facts, NOW)
    assert approved.warrant == warrant
    assert approved.state is S.APPROVED
    for bad in (
        facts.model_copy(update={"eligibility_decision": None}),
        facts.model_copy(update={"warrant": warrant.model_copy(update={"branch": "aeo/other"})}),
        facts.model_copy(update={"warrant": warrant.model_copy(update={"policy_version": 9})}),
        facts.model_copy(
            update={"warrant": warrant.model_copy(update={"status": WarrantStatus.PROPOSED})}
        ),
    ):
        with pytest.raises(MissionError):
            apply_transition(mission, S.APPROVED, bad, NOW)


@pytest.mark.parametrize(
    "target,active,fresh", [(S.REJECTED, False, True), (S.NEEDS_EVIDENCE, True, False)]
)
def test_eligibility_negative_results_do_not_activate_warrant(target, active, fresh):
    mission = sample_view(S.ELIGIBILITY_CHECK)
    warrant = sample_warrant(mission.spec)
    decision = policy_decision(
        mission.spec, sample_actor(mission.spec), warrant, active=active, fresh=fresh
    )
    facts = facts_for(
        mission,
        target,
        warrant=warrant.model_copy(update={"status": WarrantStatus.PROPOSED}),
        eligibility_decision=decision,
        policy_decision_id=decision.decision_id,
    )
    next_view = apply_transition(mission, target, facts, NOW)
    assert next_view.warrant is None and next_view.state is target


def test_current_warrant_must_be_revalidated_before_start():
    mission = sample_view(S.PLANNING)
    facts = facts_for(mission, S.EXECUTING)
    assert apply_transition(mission, S.EXECUTING, facts, NOW).started_at == NOW
    for warrant in (
        None,
        mission.warrant.model_copy(update={"status": WarrantStatus.REVOKED}),
        mission.warrant.model_copy(update={"policy_version": 9}),
    ):
        with pytest.raises(MissionError) as exc:
            apply_transition(
                mission, S.EXECUTING, facts.model_copy(update={"warrant": warrant}), NOW
            )
        assert exc.value.code is MissionErrorCode.WARRANT_INVALID


@pytest.mark.parametrize(
    "invalid",
    [
        "missing",
        "wrong_digest",
        "self_verifier",
        "wrong_tenant",
        "zero_tests",
        "failed",
        "missing_criterion",
    ],
)
def test_ready_to_deliver_requires_complete_independent_matching_evidence(invalid):
    mission = sample_view(S.VERIFYING)
    verification = report(mission)
    if invalid == "missing":
        verification = None
    elif invalid == "wrong_digest":
        verification = verification.model_copy(update={"artifact_digest": OTHER})
    elif invalid == "self_verifier":
        verifier = Principal(
            id=mission.warrant.principal.id,
            type=PrincipalType.SERVICE_WORKER,
            tenant_id=mission.spec.tenant_id,
        )
        verification = verification.model_copy(update={"verifier": verifier})
    elif invalid == "wrong_tenant":
        verification = verification.model_copy(
            update={"verifier": verification.verifier.model_copy(update={"tenant_id": uuid4()})}
        )
    elif invalid == "zero_tests":
        verification = verification.model_copy(
            update={
                "results": (
                    verification.results[0].model_copy(update={"tests_executed": 0}),
                    verification.results[1],
                )
            }
        )
    elif invalid == "failed":
        verification = report(mission, EvidenceResult.FAIL, signature=FAILURE)
    else:
        verification = verification.model_copy(update={"results": verification.results[:1]})
    facts = facts_for(mission, S.READY_TO_DELIVER, verification=verification)
    with pytest.raises(MissionError) as exc:
        apply_transition(mission, S.READY_TO_DELIVER, facts, NOW)
    assert exc.value.code is MissionErrorCode.EVIDENCE_INVALID


def test_repair_attempt_is_bounded_and_repeated_failure_is_no_progress():
    mission = sample_view(S.VERIFYING, repairs=1)
    failed = report(mission, EvidenceResult.FAIL, signature=FAILURE)
    repairing = apply_transition(
        mission, S.REPAIRING, facts_for(mission, S.REPAIRING, verification=failed), NOW
    )
    assert repairing.repair_failures == (FAILURE,)
    retry = mission.model_copy(update={"repair_failures": repairing.repair_failures})
    with pytest.raises(MissionError) as exc:
        apply_transition(
            retry, S.REPAIRING, facts_for(retry, S.REPAIRING, verification=failed), NOW
        )
    assert exc.value.code is MissionErrorCode.REPAIR_EXHAUSTED

    larger_spec = mission.spec.model_copy(
        update={"resources": mission.spec.resources.model_copy(update={"max_repair_cycles": 2})}
    )
    retry = retry.model_copy(update={"spec": larger_spec})
    with pytest.raises(MissionError) as exc:
        apply_transition(
            retry, S.REPAIRING, facts_for(retry, S.REPAIRING, verification=failed), NOW
        )
    assert exc.value.code is MissionErrorCode.NO_PROGRESS
    assert (
        apply_transition(
            retry, S.FAILED, facts_for(retry, S.FAILED, verification=failed), NOW
        ).state
        is S.FAILED
    )


def test_repair_cannot_reverify_stale_checkpoint():
    mission = sample_view(S.REPAIRING)
    executing = apply_transition(mission, S.EXECUTING, facts_for(mission, S.EXECUTING), NOW)
    assert executing.execution_started_sequence > executing.checkpoint.sequence
    with pytest.raises(MissionError) as exc:
        apply_transition(executing, S.VERIFYING, facts_for(executing, S.VERIFYING), NOW)
    assert exc.value.code is MissionErrorCode.EVIDENCE_INVALID


@pytest.mark.parametrize(
    "counter",
    ["consumed_steps", "consumed_model_requests", "consumed_seconds", "consumed_cost_microusd"],
)
def test_hard_caps_prevent_new_execution(counter):
    mission = sample_view(S.REPAIRING)
    limits = mission.spec.resources
    value = {
        "consumed_steps": limits.max_steps,
        "consumed_model_requests": limits.max_model_requests,
        "consumed_seconds": limits.max_elapsed_seconds,
        "consumed_cost_microusd": limits.max_cost_microusd,
    }[counter]
    cp = mission.checkpoint.checkpoint.model_copy(update={counter: value})
    mission = mission.model_copy(
        update={"checkpoint": mission.checkpoint.model_copy(update={"checkpoint": cp})}
    )
    with pytest.raises(MissionError) as exc:
        apply_transition(mission, S.EXECUTING, facts_for(mission, S.EXECUTING), NOW)
    assert exc.value.code is MissionErrorCode.RESOURCE_EXHAUSTED


def test_checkpoint_requires_monotonic_usage_pins_and_external_reconciliation():
    mission = sample_view(S.EXECUTING)
    effect = ExternalEffect(
        operation_id=uuid4(), correlation_digest=OTHER, state=ExternalState.UNKNOWN
    )
    artifact = ArtifactRef(id=uuid4(), digest=ARTIFACT)
    cp = sample_checkpoint(mission, steps=2, effects=(effect,), artifacts=(artifact,))
    validate_checkpoint(mission, cp)
    mission = mission.model_copy(
        update={
            "checkpoint": CheckpointView(
                id=uuid4(), sequence=5, digest=contract_digest(cp), recorded_at=NOW, checkpoint=cp
            )
        }
    )
    for changed in (
        cp,
        cp.model_copy(update={"consumed_steps": 1}),
        cp.model_copy(update={"policy_version": 99}),
        cp.model_copy(update={"external_effects": ()}),
        cp.model_copy(update={"artifacts": ()}),
        cp.model_copy(
            update={
                "external_effects": (effect.model_copy(update={"correlation_digest": EVIDENCE}),)
            }
        ),
    ):
        with pytest.raises(MissionError) as exc:
            validate_checkpoint(mission, changed)
        assert exc.value.code is MissionErrorCode.CHECKPOINT_INVALID
    with pytest.raises(MissionError) as exc:
        apply_transition(mission, S.VERIFYING, facts_for(mission, S.VERIFYING), NOW)
    assert exc.value.code is MissionErrorCode.RECONCILIATION_REQUIRED
    resolved = effect.model_copy(
        update={"state": ExternalState.RECONCILED, "outcome_digest": EVIDENCE}
    )
    validate_checkpoint(mission, cp.model_copy(update={"external_effects": (resolved,)}))


def test_cancel_on_revocation_requires_real_safe_stop_and_compensation():
    mission = sample_view(S.EXECUTING)
    cancel = apply_transition(
        mission, S.CANCEL_REQUESTED, facts_for(mission, S.CANCEL_REQUESTED, warrant=None), NOW
    )
    assert cancel.state is S.CANCEL_REQUESTED
    compensation = apply_transition(
        cancel, S.COMPENSATING, facts_for(cancel, S.COMPENSATING, warrant=None), NOW
    )
    with pytest.raises(MissionError) as exc:
        apply_transition(
            compensation,
            S.CANCELLED,
            facts_for(compensation, S.CANCELLED, checks=(G.ACTOR_AUTHORIZED,)),
            NOW,
        )
    assert exc.value.code is MissionErrorCode.GATE_DENIED
    assert (
        apply_transition(
            compensation, S.CANCELLED, facts_for(compensation, S.CANCELLED, warrant=None), NOW
        ).state
        is S.CANCELLED
    )


def test_delivery_approval_and_outcome_are_not_conflated():
    verifying = sample_view(S.VERIFYING)
    ready = apply_transition(
        verifying,
        S.READY_TO_DELIVER,
        facts_for(verifying, S.READY_TO_DELIVER, verification=report(verifying)),
        NOW,
    )
    assert ready.verified_artifact_digest == ARTIFACT
    assert not ready.execution_succeeded
    gated = facts_for(ready, S.DELIVERING)
    with pytest.raises(MissionError):
        apply_transition(
            ready,
            S.DELIVERING,
            gated.model_copy(update={"checks": (*gated.checks, G.APPROVAL_REQUIRED)}),
            NOW,
        )
    waiting = apply_transition(ready, S.WAITING_APPROVAL, facts_for(ready, S.WAITING_APPROVAL), NOW)
    with pytest.raises(MissionError):
        apply_transition(
            waiting, S.DELIVERING, facts_for(waiting, S.DELIVERING, artifact_digest=OTHER), NOW
        )
    delivering = apply_transition(waiting, S.DELIVERING, facts_for(waiting, S.DELIVERING), NOW)
    completed = apply_transition(
        delivering,
        S.COMPLETED_WITHOUT_OUTCOME,
        facts_for(delivering, S.COMPLETED_WITHOUT_OUTCOME),
        NOW,
    )
    assert completed.execution_succeeded and not completed.outcome_verified
    pending = apply_transition(
        delivering, S.PENDING_OUTCOME, facts_for(delivering, S.PENDING_OUTCOME), NOW
    )
    verified = apply_transition(
        pending, S.OUTCOME_VERIFIED, facts_for(pending, S.OUTCOME_VERIFIED), NOW
    )
    assert verified.execution_succeeded and verified.outcome_verified


@pytest.mark.parametrize("field", ["consumed_steps", "changed_files"])
def test_overrun_checkpoint_can_be_recorded_but_cannot_certify_delivery(field):
    mission = sample_view(S.VERIFYING)
    value = (
        mission.spec.resources.max_steps + 1
        if field == "consumed_steps"
        else mission.spec.constraints.max_changed_files + 1
    )
    checkpoint = mission.checkpoint.checkpoint.model_copy(update={field: value})
    validate_checkpoint(mission, checkpoint)
    mission = mission.model_copy(
        update={
            "checkpoint": mission.checkpoint.model_copy(
                update={"checkpoint": checkpoint, "digest": contract_digest(checkpoint)}
            )
        }
    )
    with pytest.raises(MissionError) as exc:
        apply_transition(
            mission,
            S.READY_TO_DELIVER,
            facts_for(mission, S.READY_TO_DELIVER, verification=report(mission)),
            NOW,
        )
    assert exc.value.code is MissionErrorCode.RESOURCE_EXHAUSTED


def test_eligibility_decision_cannot_be_rebound_to_other_actor():
    mission = sample_view(S.ELIGIBILITY_CHECK)
    warrant = sample_warrant(mission.spec)
    decision = policy_decision(mission.spec, sample_actor(mission.spec), warrant)
    context = context_for(
        mission,
        S.APPROVED,
        actor=Principal(
            id=uuid4(), type=PrincipalType.HUMAN_USER, tenant_id=mission.spec.tenant_id
        ),
    )
    facts = facts_for(
        mission,
        S.APPROVED,
        context=context,
        warrant=warrant,
        eligibility_decision=decision,
        policy_decision_id=decision.decision_id,
    )
    with pytest.raises(MissionError) as exc:
        validate_gate(
            context, facts, NOW, required_transition_checks(S.ELIGIBILITY_CHECK, S.APPROVED)
        )
    assert exc.value.code is MissionErrorCode.GATE_DENIED
