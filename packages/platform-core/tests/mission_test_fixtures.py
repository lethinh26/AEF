"""Synthetic mission fixtures; no actual authorization or external execution."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from aeo_contracts.governance import (
    ActionKind,
    AssetACL,
    AutonomyLevel,
    Charter,
    DataClass,
    EligibilityRequest,
    Environment,
    PolicySnapshot,
    Principal,
    PrincipalType,
    RiskClass,
    ScopeGrant,
    Warrant,
    WarrantStatus,
    contract_digest,
)
from aeo_contracts.missions import (
    AcceptanceCriterion,
    AcceptanceKind,
    CheckpointView,
    CriterionEvidence,
    DeliveryKind,
    EvidenceResult,
    GateCheck,
    GateContext,
    MissionCheckpointSpec,
    MissionConstraints,
    MissionOperation,
    MissionPermissions,
    MissionResources,
    MissionSpec,
    MissionState,
    MissionTarget,
    MissionType,
    MissionView,
    OutcomeMeasurement,
    PermissionMode,
    TransitionCommand,
    TrustedGateFacts,
    VerificationReport,
)
from aeo_platform.governance import evaluate_eligibility
from aeo_platform.mission_lifecycle import required_transition_checks

NOW = datetime(2026, 1, 1, tzinfo=UTC)
ARTIFACT = "sha256:" + "a" * 64
EVIDENCE = "sha256:" + "b" * 64
WORKSPACE = "sha256:" + "c" * 64
FAILURE = "sha256:" + "d" * 64
BASE = "e" * 40
OTHER = "sha256:" + "f" * 64


def sample_spec(*, tenant=None, goal=None, asset=None, human=None, repairs=2):
    return MissionSpec(
        id=uuid4(),
        tenant_id=tenant or uuid4(),
        goal_id=goal or uuid4(),
        goal_version=1,
        type=MissionType.REPAIR,
        objective="Repair the isolated regression",
        target=MissionTarget(
            asset_id=asset or uuid4(),
            base_commit=BASE,
            base_branch="main",
            branch="aeo/mission",
        ),
        acceptance=(
            AcceptanceCriterion(
                id="baseline", kind=AcceptanceKind.TEST, verifier_ref="ci:baseline", required=True
            ),
            AcceptanceCriterion(
                id="regression",
                kind=AcceptanceKind.TEST,
                verifier_ref="ci:regression",
                required=True,
            ),
        ),
        constraints=MissionConstraints(
            protected_paths=("infra/production/**", ".env*"),
            forbidden_actions=(ActionKind.DEPLOY_PRODUCTION, ActionKind.EXPORT_SECRETS),
            max_changed_files=10,
        ),
        resources=MissionResources(
            max_cost_microusd=1000000,
            max_steps=20,
            max_model_requests=30,
            max_elapsed_seconds=600,
            max_repair_cycles=repairs,
        ),
        permissions=MissionPermissions(
            mode=PermissionMode.BRANCH_ONLY,
            requested_actions=(
                ActionKind.READ_CODE,
                ActionKind.BRANCH_PATCH,
                ActionKind.RUN_TESTS,
                ActionKind.CREATE_PR,
            ),
        ),
        outcome_measurement=OutcomeMeasurement(metric_refs=("ci_rate",), observation_window="7d"),
        delivery=DeliveryKind.PULL_REQUEST,
        human_contact_id=human or uuid4(),
    )


def sample_actor(spec):
    return Principal(
        id=spec.human_contact_id, type=PrincipalType.HUMAN_USER, tenant_id=spec.tenant_id
    )


def sample_warrant(spec, *, version=1, now=NOW):
    return Warrant(
        id=spec.id,
        tenant_id=spec.tenant_id,
        goal_id=spec.goal_id,
        goal_version=spec.goal_version,
        principal=Principal(id=uuid4(), type=PrincipalType.AGENT_RUN, tenant_id=spec.tenant_id),
        version=1,
        policy_version=2,
        plan_version=version,
        status=WarrantStatus.ACTIVE,
        valid_from=now - timedelta(seconds=10),
        expires_at=now + timedelta(hours=1),
        scope=ScopeGrant(
            asset_ids=(spec.target.asset_id,),
            actions=spec.permissions.requested_actions,
            environments=(Environment.SANDBOX,),
            data_classes=(DataClass.INTERNAL,),
            base_branches=(spec.target.base_branch,),
            max_risk=RiskClass.R1,
            max_autonomy=AutonomyLevel.A2,
        ),
        base_commit=spec.target.base_commit,
        branch=spec.target.branch,
        base_branch=spec.target.base_branch,
        protected_paths=spec.constraints.protected_paths,
        forbidden_actions=spec.constraints.forbidden_actions,
    )


def policy_decision(spec, actor, warrant, now=NOW, *, fresh=True, active=True):
    proposed = warrant.model_copy(update={"status": WarrantStatus.PROPOSED})
    snapshot = PolicySnapshot(
        policy_version=warrant.policy_version,
        authority_epoch=1,
        valid_until=now + timedelta(seconds=30),
        authenticated_principal=actor,
        charter=Charter(
            tenant_id=spec.tenant_id,
            goal_id=spec.goal_id,
            goal_version=spec.goal_version,
            owner_id=spec.human_contact_id,
            organization_active=active,
            goal_active=True,
            owner_active=True,
            source_fresh=fresh,
            organization_scope=warrant.scope,
            goal_scope=warrant.scope,
        ),
        asset_acl=AssetACL(
            tenant_id=spec.tenant_id,
            asset_id=spec.target.asset_id,
            authorized_principals=(actor.id, warrant.principal.id),
            human_approvers=(spec.human_contact_id,),
            scope=warrant.scope,
            data_class=DataClass.INTERNAL,
        ),
        controls=(),
        warrant=None,
    )
    return evaluate_eligibility(
        EligibilityRequest(principal=actor, proposed_warrant=proposed), snapshot, now=now
    )


def sample_checkpoint(mission, *, artifact=ARTIFACT, steps=1, effects=(), artifacts=()):
    return MissionCheckpointSpec(
        plan_version=mission.current_plan_version,
        warrant_version=mission.warrant.version,
        policy_version=mission.warrant.policy_version,
        task_id=uuid4(),
        step_id=steps,
        base_commit=mission.spec.target.base_commit,
        workspace_digest=WORKSPACE,
        artifact_digest=artifact,
        artifacts=artifacts,
        external_effects=effects,
        consumed_steps=steps,
        consumed_model_requests=steps,
        consumed_seconds=steps,
        consumed_cost_microusd=steps,
        changed_files=1,
    )


def sample_view(state=MissionState.PROPOSED, *, repairs=2):
    spec = sample_spec(repairs=repairs)
    warrant = (
        sample_warrant(spec)
        if state not in {MissionState.PROPOSED, MissionState.ELIGIBILITY_CHECK}
        else None
    )
    view = MissionView(
        spec=spec,
        current_plan_version=1,
        row_version=5,
        state=state,
        warrant=warrant,
        repair_failures=(),
        candidate_artifact_digest=None,
        verified_artifact_digest=None,
        delivered_artifact_digest=None,
        started_at=None,
        execution_started_sequence=None,
        checkpoint=None,
        created_at=NOW - timedelta(minutes=1),
        updated_at=NOW,
    )
    if state in {
        MissionState.EXECUTING,
        MissionState.VERIFYING,
        MissionState.REPAIRING,
        MissionState.READY_TO_DELIVER,
        MissionState.WAITING_APPROVAL,
        MissionState.DELIVERING,
        MissionState.PENDING_OUTCOME,
    }:
        cp = sample_checkpoint(view)
        view = view.model_copy(
            update={
                "started_at": NOW - timedelta(seconds=20),
                "execution_started_sequence": 3,
                "checkpoint": CheckpointView(
                    id=uuid4(),
                    sequence=4,
                    digest=contract_digest(cp),
                    recorded_at=NOW,
                    checkpoint=cp,
                ),
                "candidate_artifact_digest": ARTIFACT
                if state is not MissionState.EXECUTING
                else None,
                "verified_artifact_digest": ARTIFACT
                if state
                in {
                    MissionState.READY_TO_DELIVER,
                    MissionState.WAITING_APPROVAL,
                    MissionState.DELIVERING,
                    MissionState.PENDING_OUTCOME,
                }
                else None,
                "delivered_artifact_digest": ARTIFACT
                if state is MissionState.PENDING_OUTCOME
                else None,
            }
        )
    return view


def report(mission, result=EvidenceResult.PASS, *, signature=None):
    return VerificationReport(
        evidence_id=uuid4(),
        verifier=Principal(
            id=uuid4(), type=PrincipalType.SERVICE_WORKER, tenant_id=mission.spec.tenant_id
        ),
        artifact_digest=mission.candidate_artifact_digest or ARTIFACT,
        report_digest=EVIDENCE,
        results=tuple(
            CriterionEvidence(
                criterion_id=criterion.id, result=result, evidence_digest=EVIDENCE, tests_executed=1
            )
            for criterion in mission.spec.acceptance
        ),
        failure_signature=signature,
    )


def context_for(mission, target, actor=None):
    actor = actor or sample_actor(mission.spec)
    command = TransitionCommand(
        operation_id=uuid4(), expected_row_version=mission.row_version, target=target
    )
    return GateContext(
        operation=MissionOperation.TRANSITION,
        actor=actor,
        mission_id=mission.spec.id,
        tenant_id=mission.spec.tenant_id,
        goal_id=mission.spec.goal_id,
        goal_version=mission.spec.goal_version,
        asset_id=mission.spec.target.asset_id,
        row_version=mission.row_version,
        plan_version=mission.current_plan_version,
        spec_digest=contract_digest(mission.spec),
        command_digest=contract_digest(command),
        current_state=mission.state,
        target_state=target,
    )


def facts_for(mission, target, *, now=NOW, context=None, **changes):
    context = context or context_for(mission, target)
    data = dict(
        gate_id=uuid4(),
        context_digest=context.digest,
        observed_at=now,
        expires_at=now + timedelta(seconds=20),
        checks=tuple(required_transition_checks(mission.state, target)),
        evidence_digest=EVIDENCE,
        policy_decision_id=uuid4(),
        warrant=mission.warrant,
        artifact_digest=ARTIFACT,
    )
    return TrustedGateFacts(**(data | changes))


def basic_gate(context, now, checks=(GateCheck.ACTOR_AUTHORIZED,)):
    return TrustedGateFacts(
        gate_id=uuid4(),
        context_digest=context.digest,
        observed_at=now,
        expires_at=now + timedelta(seconds=20),
        checks=checks,
        evidence_digest=EVIDENCE,
    )
