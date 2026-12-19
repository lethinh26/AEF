from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from aeo_contracts.governance import (
    DRAFT_ACTIONS,
    ActionFacts,
    ActionKind,
    ActionRequest,
    ActionState,
    ActionTarget,
    ApprovalRecord,
    AssetACL,
    AutonomyLevel,
    Charter,
    ControlMode,
    ControlScope,
    DataClass,
    DecisionOutcome,
    EligibilityRequest,
    Environment,
    GovernanceControl,
    PolicySnapshot,
    Principal,
    PrincipalType,
    ReasonCode,
    RiskClass,
    ScopeGrant,
    Warrant,
    WarrantStatus,
    contract_digest,
    digest_tool_arguments,
)
from aeo_contracts.missions import (
    DeliveryKind,
    MissionPermissions,
    MissionState,
    PermissionMode,
)
from aeo_platform import runtime_tools
from aeo_platform.authority import _allowed_acl
from aeo_platform.governance import GatewayAuthorizer, evaluate_action, evaluate_eligibility
from aeo_platform.mission_lifecycle import (
    MissionError,
    MissionErrorCode,
    _validate_warrant,
    apply_transition,
)
from mission_test_fixtures import NOW as MISSION_NOW
from mission_test_fixtures import facts_for, sample_view, sample_warrant
from pydantic import ValidationError

NOW = datetime(2026, 1, 1, tzinfo=UTC)
ARG_DIGEST = "sha256:" + "a" * 64
ARTIFACT_DIGEST = "sha256:" + "b" * 64
BASE_COMMIT = "c" * 40


def fixture(kind=ActionKind.BRANCH_PATCH):
    tenant, goal, asset, mission, owner = (uuid4() for _ in range(5))
    run = Principal(id=uuid4(), type=PrincipalType.AGENT_RUN, tenant_id=tenant)
    human = Principal(id=owner, type=PrincipalType.HUMAN_USER, tenant_id=tenant)
    reviewer = Principal(id=uuid4(), type=PrincipalType.HUMAN_USER, tenant_id=tenant)
    parent_scope = ScopeGrant(
        asset_ids=(asset,),
        actions=(
            ActionKind.READ_CODE,
            ActionKind.BRANCH_PATCH,
            ActionKind.RUN_TESTS,
            ActionKind.CREATE_PR,
            ActionKind.PUBLISH_DRAFT,
            ActionKind.MERGE_PROTECTED,
            ActionKind.DEPLOY_STAGING,
        ),
        environments=(Environment.SANDBOX, Environment.STAGING),
        data_classes=(DataClass.INTERNAL,),
        base_branches=("main", "release"),
        max_risk=RiskClass.R3,
        max_autonomy=AutonomyLevel.A3,
    )
    staged = kind in {ActionKind.MERGE_PROTECTED, ActionKind.DEPLOY_STAGING}
    environment = Environment.STAGING if staged else Environment.SANDBOX
    actions = (
        (ActionKind.CREATE_PR, ActionKind.PUBLISH_DRAFT)
        if kind is ActionKind.PUBLISH_DRAFT
        else (kind,)
    )
    scope = parent_scope.model_copy(
        update={
            "actions": actions,
            "environments": (environment,),
            "max_risk": RiskClass.R3 if staged else RiskClass.R1,
            "max_autonomy": AutonomyLevel.A3 if staged else AutonomyLevel.A2,
        }
    )
    warrant = Warrant(
        id=mission,
        tenant_id=tenant,
        goal_id=goal,
        goal_version=1,
        principal=run,
        version=2,
        policy_version=3,
        plan_version=4,
        status=WarrantStatus.ACTIVE,
        valid_from=NOW - timedelta(minutes=1),
        expires_at=NOW + timedelta(minutes=30),
        scope=scope,
        base_commit=BASE_COMMIT,
        branch="aeo/mission",
        base_branch="main",
        protected_paths=("infra/production/**",),
    )
    charter = Charter(
        tenant_id=tenant,
        goal_id=goal,
        goal_version=1,
        owner_id=owner,
        organization_active=True,
        goal_active=True,
        owner_active=True,
        source_fresh=True,
        organization_scope=parent_scope,
        goal_scope=parent_scope,
    )
    acl = AssetACL(
        tenant_id=tenant,
        asset_id=asset,
        authorized_principals=(run.id, owner),
        human_approvers=(owner, reviewer.id),
        scope=parent_scope,
        data_class=DataClass.INTERNAL,
        protected_paths=("config/secret.json",),
    )
    snapshot = PolicySnapshot(
        policy_version=3,
        authority_epoch=5,
        valid_until=NOW + timedelta(minutes=1),
        authenticated_principal=run,
        charter=charter,
        asset_acl=acl,
        controls=(),
        warrant=warrant,
    )
    request = ActionRequest(
        principal=run,
        mission_id=mission,
        goal_id=goal,
        warrant_version=2,
        plan_version=4,
        policy_version=3,
        target=ActionTarget(
            kind=kind,
            asset_id=asset,
            environment=environment,
            args_digest=ARG_DIGEST,
            base_commit=BASE_COMMIT,
            branch=warrant.branch,
            target_branch=(
                "main" if kind in (DRAFT_ACTIONS | {ActionKind.MERGE_PROTECTED}) else None
            ),
            paths=("src/app.py",),
            artifact_digest=(
                ARTIFACT_DIGEST
                if kind in (DRAFT_ACTIONS | {ActionKind.MERGE_PROTECTED, ActionKind.DEPLOY_STAGING})
                else None
            ),
        ),
    )
    facts = ActionFacts(
        request_digest=contract_digest(request),
        risk=RiskClass.R0,  # Action minima cannot be lowered by a mistaken classifier.
        tool_args_validated=True,
        canonical_paths_verified=True,
        sandbox_attested=True,
        data_policy_allowed=True,
        budget_available=True,
        lease_available=True,
        rate_available=True,
        evidence_ready=True,
        required_approvals=0,
    )
    return request, ActionState(snapshot=snapshot, facts=facts), human, reviewer


def changed_request(request, state, **target_updates):
    changed = request.model_copy(
        update={"target": request.target.model_copy(update=target_updates)}
    )
    return changed, state.model_copy(
        update={
            "facts": state.facts.model_copy(update={"request_digest": contract_digest(changed)})
        }
    )


def changed_snapshot(state, **updates):
    return state.model_copy(update={"snapshot": state.snapshot.model_copy(update=updates)})


def result(request, state):
    return evaluate_action(request, state, now=NOW)


def test_valid_branch_policy_and_immutable_audit_contract():
    request, state, *_ = fixture()
    decision = result(request, state)
    assert decision.outcome is DecisionOutcome.ALLOW
    assert decision.reason_code is ReasonCode.ALLOWED
    assert decision.binding.risk is RiskClass.R1
    assert decision.binding.request_digest == contract_digest(request)
    assert decision.expires_at == NOW + timedelta(seconds=30)
    assert "src/app.py" not in decision.model_dump_json()
    assert ARG_DIGEST not in decision.model_dump_json()
    with pytest.raises(ValidationError):
        decision.reason_code = ReasonCode.AUTHORITY_CHANGED


def test_argument_digest_is_canonical_and_rejects_non_json():
    assert digest_tool_arguments({"b": [True, None], "a": 1}) == digest_tool_arguments(
        {"a": 1, "b": [True, None]}
    )
    assert digest_tool_arguments({"a": 1}) != digest_tool_arguments({"a": "1"})
    with pytest.raises(ValueError):
        digest_tool_arguments({"a": {1: "ambiguous"}})
    with pytest.raises(ValueError):
        digest_tool_arguments({"a": float("nan")})


def test_warrant_cannot_target_unapproved_base_branch():
    request, state, *_ = fixture(ActionKind.CREATE_PR)
    request, state = changed_request(request, state, target_branch="restricted")
    warrant = state.snapshot.warrant.model_copy(update={"base_branch": "restricted"})
    assert (
        result(request, changed_snapshot(state, warrant=warrant)).reason_code
        is ReasonCode.TARGET_MISMATCH
    )
    warrant = warrant.model_copy(
        update={"scope": warrant.scope.model_copy(update={"base_branches": ("restricted",)})}
    )
    assert (
        result(request, changed_snapshot(state, warrant=warrant)).reason_code
        is ReasonCode.SCOPE_EXCEEDED
    )


@pytest.mark.parametrize("path", ["secret.json", "src/secret.json", "src/deep/secret.json"])
def test_recursive_glob_protects_root_and_nested_paths(path):
    request, state, *_ = fixture()
    request, state = changed_request(request, state, paths=(path,))
    acl = state.snapshot.asset_acl.model_copy(update={"protected_paths": ("**/secret.json",)})
    assert (
        result(request, changed_snapshot(state, asset_acl=acl)).reason_code
        is ReasonCode.PROTECTED_PATH
    )


def test_artifact_delivery_requires_enumerated_changed_paths():
    request, state, *_ = fixture(ActionKind.CREATE_PR)
    request, state = changed_request(request, state, paths=())
    assert result(request, state).reason_code is ReasonCode.UNSAFE_PATH


def test_eligibility_requires_proposed_warrant_and_monotonic_scope():
    request, state, owner, _ = fixture()
    snapshot = state.snapshot.model_copy(update={"authenticated_principal": owner, "warrant": None})
    warrant = state.snapshot.warrant.model_copy(update={"status": WarrantStatus.PROPOSED})
    candidate = EligibilityRequest(principal=owner, proposed_warrant=warrant)
    allowed = evaluate_eligibility(candidate, snapshot, now=NOW)
    assert allowed.outcome is DecisionOutcome.ALLOW
    assert allowed.binding is None

    expanded = warrant.scope.model_copy(update={"max_autonomy": AutonomyLevel.A5})
    unsafe = candidate.model_copy(
        update={"proposed_warrant": warrant.model_copy(update={"scope": expanded})}
    )
    assert evaluate_eligibility(unsafe, snapshot, now=NOW).reason_code is ReasonCode.SCOPE_EXCEEDED
    assert (
        evaluate_eligibility(candidate, None, now=NOW).reason_code
        is ReasonCode.AUTHORITY_UNAVAILABLE
    )
    stale = snapshot.model_copy(
        update={"charter": snapshot.charter.model_copy(update={"source_fresh": False})}
    )
    assert (
        evaluate_eligibility(candidate, stale, now=NOW).outcome is DecisionOutcome.REQUIRE_EVIDENCE
    )


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("authenticated_principal", None, ReasonCode.UNAUTHENTICATED),
        ("valid_until", NOW, ReasonCode.SNAPSHOT_EXPIRED),
        ("policy_version", 9, ReasonCode.VERSION_MISMATCH),
        ("warrant", None, ReasonCode.WARRANT_INVALID),
    ],
)
def test_authority_missing_expired_or_changed(field, value, reason):
    request, state, *_ = fixture()
    assert result(request, changed_snapshot(state, **{field: value})).reason_code is reason


def test_cross_tenant_and_inactive_owner_denied():
    request, state, *_ = fixture()
    wrong_tenant = state.snapshot.asset_acl.model_copy(update={"tenant_id": uuid4()})
    assert (
        result(request, changed_snapshot(state, asset_acl=wrong_tenant)).reason_code
        is ReasonCode.TENANT_MISMATCH
    )
    inactive = state.snapshot.charter.model_copy(update={"owner_active": False})
    assert (
        result(request, changed_snapshot(state, charter=inactive)).reason_code
        is ReasonCode.CHARTER_INACTIVE
    )


def test_acl_revocation_and_warrant_expiry():
    request, state, *_ = fixture()
    acl = state.snapshot.asset_acl.model_copy(update={"authorized_principals": ()})
    assert (
        result(request, changed_snapshot(state, asset_acl=acl)).reason_code
        is ReasonCode.ACCESS_DENIED
    )
    expired = state.snapshot.warrant.model_copy(update={"expires_at": NOW})
    assert (
        result(request, changed_snapshot(state, warrant=expired)).reason_code
        is ReasonCode.WARRANT_INVALID
    )


@pytest.mark.parametrize(
    ("mode", "reason"),
    [
        (ControlMode.FREEZE_WRITE, ReasonCode.FROZEN),
        (ControlMode.REVOKE, ReasonCode.REVOKED),
        (ControlMode.STOP, ReasonCode.STOPPED),
        (ControlMode.QUARANTINE, ReasonCode.QUARANTINED),
    ],
)
def test_global_and_matching_scoped_controls_deny(mode, reason):
    request, state, *_ = fixture()
    for scope in (
        ControlScope(),
        ControlScope(tenant_id=request.principal.tenant_id),
        ControlScope(tenant_id=request.principal.tenant_id, mission_id=request.mission_id),
        ControlScope(tenant_id=request.principal.tenant_id, goal_id=request.goal_id),
        ControlScope(tenant_id=request.principal.tenant_id, asset_id=request.target.asset_id),
        ControlScope(tenant_id=request.principal.tenant_id, principal_id=request.principal.id),
    ):
        control = GovernanceControl(id=uuid4(), mode=mode, scope=scope)
        assert result(request, changed_snapshot(state, controls=(control,))).reason_code is reason

    unrelated = GovernanceControl(
        id=uuid4(),
        mode=mode,
        scope=ControlScope(tenant_id=request.principal.tenant_id, mission_id=uuid4()),
    )
    assert (
        result(request, changed_snapshot(state, controls=(unrelated,))).outcome
        is DecisionOutcome.ALLOW
    )


def test_freeze_keeps_read_only_observation_but_stop_does_not():
    request, state, *_ = fixture(ActionKind.READ_CODE)
    freeze = GovernanceControl(id=uuid4(), mode=ControlMode.FREEZE_WRITE, scope=ControlScope())
    stop = GovernanceControl(id=uuid4(), mode=ControlMode.STOP, scope=ControlScope())
    assert (
        result(request, changed_snapshot(state, controls=(freeze,))).outcome
        is DecisionOutcome.ALLOW
    )
    assert (
        result(request, changed_snapshot(state, controls=(freeze, stop))).reason_code
        is ReasonCode.STOPPED
    )


@pytest.mark.parametrize(
    "path",
    [
        "../secrets",
        "src/../secrets",
        "/etc/passwd",
        "C:/Windows/system.ini",
        "src\\..\\secret",
        "src/**",
        "src/./app.py",
        "src//app.py",
        "src/FILE~1",
        "src/CON.txt",
        "src/app.py:stream",
        "src/secret. ",
        "src/%2e%2e/key",
        ".env",
        "src/.ENV.local",
        "src/.git/config",
    ],
)
def test_path_escape_glob_alias_and_secret_path_denied(path):
    request, state, *_ = fixture()
    request, state = changed_request(request, state, paths=(path,))
    assert result(request, state).reason_code is ReasonCode.UNSAFE_PATH


@pytest.mark.parametrize(
    "path", ["infra/production/db.sql", "INFRA/Production", "config/secret.json"]
)
def test_protected_paths_denied(path):
    request, state, *_ = fixture()
    request, state = changed_request(request, state, paths=(path,))
    assert result(request, state).reason_code is ReasonCode.PROTECTED_PATH


@pytest.mark.parametrize(
    ("field", "reason"),
    [
        ("canonical_paths_verified", ReasonCode.UNSAFE_PATH),
        ("tool_args_validated", ReasonCode.INVALID_TOOL_ARGS),
        ("sandbox_attested", ReasonCode.SANDBOX_UNVERIFIED),
        ("data_policy_allowed", ReasonCode.DATA_POLICY_DENIED),
        ("budget_available", ReasonCode.BUDGET_UNAVAILABLE),
        ("lease_available", ReasonCode.LEASE_UNAVAILABLE),
        ("rate_available", ReasonCode.RATE_LIMITED),
    ],
)
def test_missing_trusted_fact_fails_closed(field, reason):
    request, state, *_ = fixture()
    facts = state.facts.model_copy(update={field: False})
    assert result(request, state.model_copy(update={"facts": facts})).reason_code is reason


def test_unknown_action_and_malformed_contract_are_rejected():
    request, state, *_ = fixture()
    with pytest.raises(ValidationError):
        ActionTarget.model_validate({**request.target.model_dump(), "kind": "shell.exec"})
    with pytest.raises(ValidationError):
        ActionTarget.model_validate({**request.target.model_dump(), "args_digest": "not-a-hash"})
    with pytest.raises(ValidationError):
        ControlScope(goal_id=request.goal_id)
    with pytest.raises(ValidationError):
        ActionFacts.model_validate({**state.facts.model_dump(), "budget_available": "true"})


@pytest.mark.parametrize(
    "kind",
    [
        ActionKind.DEPLOY_PRODUCTION,
        ActionKind.DELETE_DATABASE,
        ActionKind.MODIFY_ROOT_IAM,
        ActionKind.EXPORT_SECRETS,
        ActionKind.HOST_SHELL,
        ActionKind.EXTERNAL_NETWORK,
    ],
)
def test_explicitly_forbidden_actions_cannot_be_granted(kind):
    request, state, *_ = fixture()
    request, state = changed_request(request, state, kind=kind)
    assert result(request, state).reason_code is ReasonCode.ACTION_FORBIDDEN


@pytest.mark.parametrize(
    "change",
    [
        {"asset_id": uuid4()},
        {"branch": "main"},
        {"base_commit": "d" * 40},
        {"target_branch": "main"},
        {"environment": Environment.STAGING},
    ],
)
def test_action_target_must_match_exact_warrant(change):
    request, state, *_ = fixture()
    request, state = changed_request(request, state, **change)
    assert result(request, state).reason_code is ReasonCode.TARGET_MISMATCH


def test_args_change_requires_fresh_trusted_facts():
    request, state, *_ = fixture()
    mutated = request.model_copy(
        update={"target": request.target.model_copy(update={"args_digest": ARTIFACT_DIGEST})}
    )
    assert result(mutated, state).reason_code is ReasonCode.INVALID_TOOL_ARGS


def approval_for(request, state, human):
    decision = result(request, state)
    assert decision.outcome is DecisionOutcome.REQUIRE_APPROVAL
    return ApprovalRecord(
        id=uuid4(),
        binding=decision.binding,
        approver=human,
        approved_at=NOW - timedelta(seconds=5),
        expires_at=NOW + timedelta(seconds=10),
    )


def test_high_risk_evidence_then_bound_approval():
    request, state, owner, _ = fixture(ActionKind.MERGE_PROTECTED)
    facts = state.facts.model_copy(update={"evidence_ready": False})
    assert (
        result(request, state.model_copy(update={"facts": facts})).outcome
        is DecisionOutcome.REQUIRE_EVIDENCE
    )
    approval = approval_for(request, state, owner)
    allowed = result(request, state.model_copy(update={"approvals": (approval,)}))
    assert allowed.outcome is DecisionOutcome.ALLOW
    assert allowed.binding.risk is RiskClass.R2
    assert allowed.approval_ids == (approval.id,)
    assert allowed.expires_at == approval.expires_at


@pytest.mark.parametrize(
    "change", ["artifact", "args", "branch", "policy", "plan", "epoch", "risk"]
)
def test_approval_invalidated_by_changed_binding(change):
    request, state, owner, _ = fixture(ActionKind.MERGE_PROTECTED)
    approval = approval_for(request, state, owner)
    state = state.model_copy(update={"approvals": (approval,)})
    if change == "artifact":
        request, state = changed_request(request, state, artifact_digest=ARG_DIGEST)
    elif change == "args":
        request, state = changed_request(request, state, args_digest=ARTIFACT_DIGEST)
    elif change == "branch":
        request, state = changed_request(request, state, target_branch="release")
        warrant = state.snapshot.warrant.model_copy(update={"base_branch": "release"})
        state = changed_snapshot(state, warrant=warrant)
    elif change == "policy":
        request = request.model_copy(update={"policy_version": 4})
        warrant = state.snapshot.warrant.model_copy(update={"policy_version": 4})
        state = changed_snapshot(state, policy_version=4, warrant=warrant)
    elif change == "plan":
        request = request.model_copy(update={"plan_version": 5})
        warrant = state.snapshot.warrant.model_copy(update={"plan_version": 5})
        state = changed_snapshot(state, warrant=warrant)
    elif change == "epoch":
        state = changed_snapshot(state, authority_epoch=6)
    else:
        state = state.model_copy(
            update={"facts": state.facts.model_copy(update={"risk": RiskClass.R3})}
        )
    state = state.model_copy(
        update={
            "facts": state.facts.model_copy(update={"request_digest": contract_digest(request)})
        }
    )
    assert result(request, state).outcome is DecisionOutcome.REQUIRE_APPROVAL


@pytest.mark.parametrize("invalid", ["consumed", "expired", "agent", "tenant", "not_authorized"])
def test_fake_or_replayed_approval_is_not_authority(invalid):
    request, state, owner, _ = fixture(ActionKind.MERGE_PROTECTED)
    approval = approval_for(request, state, owner)
    if invalid == "consumed":
        approval = approval.model_copy(update={"consumed_at": NOW})
    elif invalid == "expired":
        approval = approval.model_copy(update={"expires_at": NOW})
    elif invalid == "agent":
        approval = approval.model_copy(
            update={"approver": owner.model_copy(update={"type": PrincipalType.AGENT_RUN})}
        )
    elif invalid == "tenant":
        approval = approval.model_copy(
            update={"approver": owner.model_copy(update={"tenant_id": uuid4()})}
        )
    else:
        approval = approval.model_copy(
            update={"approver": owner.model_copy(update={"id": uuid4()})}
        )
    assert (
        result(request, state.model_copy(update={"approvals": (approval,)})).outcome
        is DecisionOutcome.REQUIRE_APPROVAL
    )


def test_dual_control_requires_distinct_current_humans():
    request, state, owner, reviewer = fixture(ActionKind.MERGE_PROTECTED)
    state = state.model_copy(
        update={"facts": state.facts.model_copy(update={"required_approvals": 2})}
    )
    first = approval_for(request, state, owner)
    duplicate = first.model_copy(update={"id": uuid4()})
    state = state.model_copy(update={"approvals": (first, duplicate)})
    assert result(request, state).outcome is DecisionOutcome.REQUIRE_APPROVAL
    second = approval_for(request, state, reviewer)
    state = state.model_copy(update={"approvals": (first, second)})
    assert result(request, state).approval_ids == (first.id, second.id)


class FakeAtomicStore:
    """Single-process test double for the interface, not production storage."""

    def __init__(self, state):
        self.state = state
        self.decisions = []
        self.permits = {}
        self.claimed = set()
        self.claim_denials = []
        self.fail_load = False
        self.fail_commit = False
        self.conflict = False
        self.fail_claim = False

    async def load_action_state(self, request):
        if self.fail_load:
            raise RuntimeError("authority down")
        return self.state

    async def commit_authorization(self, request, state, decision, permit):
        if self.fail_commit:
            raise TimeoutError("unknown transaction result")
        if permit is not None and (self.conflict or state != self.state):
            return False
        self.decisions.append(decision)
        if permit is not None:
            self.permits[permit.permit_id] = permit
            approvals = tuple(
                approval.model_copy(update={"consumed_at": NOW})
                if approval.id in decision.approval_ids
                else approval
                for approval in self.state.approvals
            )
            self.state = self.state.model_copy(update={"approvals": approvals})
        return True

    async def claim_for_execution(self, request, permit):
        if self.fail_claim:
            raise RuntimeError("store unavailable")
        if (
            self.permits.get(permit.permit_id) != permit
            or permit.permit_id in self.claimed
            or permit.binding.authority_epoch != self.state.snapshot.authority_epoch
            or permit.binding.policy_version != self.state.snapshot.policy_version
            or permit.binding.request_digest != contract_digest(request)
        ):
            return False
        self.claimed.add(permit.permit_id)
        return True

    async def append_claim_denial(self, denial):
        self.claim_denials.append(denial)


@pytest.mark.asyncio
async def test_gateway_commits_audit_before_permit_and_claims_once():
    request, state, *_ = fixture()
    store = FakeAtomicStore(state)
    gateway = GatewayAuthorizer(store, clock=lambda: NOW)
    authorization = await gateway.authorize(request)
    permit = authorization.permit
    assert permit is not None
    assert store.decisions == [authorization.decision]
    assert store.permits[permit.permit_id] == permit
    forged = permit.model_copy(update={"permit_id": uuid4()})
    assert not await gateway.claim_for_execution(request, forged)
    altered, _ = changed_request(request, state, args_digest=ARTIFACT_DIGEST)
    assert not await gateway.claim_for_execution(altered, permit)
    assert await gateway.claim_for_execution(request, permit)
    assert not await gateway.claim_for_execution(request, permit)
    assert [item.reason_code for item in store.claim_denials] == [
        ReasonCode.PERMIT_REJECTED,
        ReasonCode.PERMIT_INVALID,
        ReasonCode.PERMIT_REJECTED,
    ]
    assert "src/app.py" not in store.claim_denials[1].model_dump_json()


@pytest.mark.asyncio
async def test_gateway_revocation_between_authorization_and_execution():
    request, state, *_ = fixture()
    store = FakeAtomicStore(state)
    gateway = GatewayAuthorizer(store, clock=lambda: NOW)
    permit = (await gateway.authorize(request)).permit
    assert permit is not None
    control = GovernanceControl(
        id=uuid4(),
        mode=ControlMode.REVOKE,
        scope=ControlScope(tenant_id=request.principal.tenant_id, goal_id=request.goal_id),
    )
    store.state = changed_snapshot(state, authority_epoch=6, controls=(control,))
    assert not await gateway.claim_for_execution(request, permit)
    denied = await gateway.authorize(request)
    assert denied.permit is None
    assert denied.decision.reason_code is ReasonCode.REVOKED


@pytest.mark.asyncio
async def test_gateway_consumed_approval_cannot_authorize_a_second_permit():
    request, state, owner, _ = fixture(ActionKind.MERGE_PROTECTED)
    approval = approval_for(request, state, owner)
    store = FakeAtomicStore(state.model_copy(update={"approvals": (approval,)}))
    gateway = GatewayAuthorizer(store, clock=lambda: NOW)
    first = await gateway.authorize(request)
    assert first.permit is not None
    second = await gateway.authorize(request)
    assert second.permit is None
    assert second.decision.outcome is DecisionOutcome.REQUIRE_APPROVAL


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["fail_load", "fail_commit", "conflict"])
async def test_gateway_fails_closed_when_authority_or_transaction_unavailable(failure):
    request, state, *_ = fixture()
    store = FakeAtomicStore(state)
    setattr(store, failure, True)
    gateway = GatewayAuthorizer(store, clock=lambda: NOW)
    authorization = await gateway.authorize(request)
    assert authorization.permit is None
    assert authorization.decision.outcome is DecisionOutcome.DENY
    assert not store.permits


@pytest.mark.asyncio
async def test_gateway_claim_failure_and_expiry_are_denied():
    request, state, *_ = fixture()
    store = FakeAtomicStore(state)
    gateway = GatewayAuthorizer(store, clock=lambda: NOW)
    permit = (await gateway.authorize(request)).permit
    assert permit is not None
    store.fail_claim = True
    assert not await gateway.claim_for_execution(request, permit)
    store.fail_claim = False
    expired_gateway = GatewayAuthorizer(store, clock=lambda: permit.expires_at)
    assert not await expired_gateway.claim_for_execution(request, permit)
    assert [item.reason_code for item in store.claim_denials] == [
        ReasonCode.AUTHORITY_UNAVAILABLE,
        ReasonCode.PERMIT_EXPIRED,
    ]


@pytest.mark.asyncio
async def test_malformed_authority_response_fails_closed():
    request, state, *_ = fixture()
    store = FakeAtomicStore(state)
    store.state = {"snapshot": "untrusted shape"}
    authorization = await GatewayAuthorizer(store, clock=lambda: NOW).authorize(request)
    assert authorization.permit is None
    assert authorization.decision.reason_code is ReasonCode.AUTHORITY_UNAVAILABLE


def test_publish_draft_contract_acl_spec_and_warrant_invariants():
    assert ActionKind.PUBLISH_DRAFT == "git.publish_branch_and_create_pr"
    assert DRAFT_ACTIONS == frozenset({ActionKind.CREATE_PR, ActionKind.PUBLISH_DRAFT})
    assert ActionKind.PUBLISH_DRAFT not in runtime_tools._SUPPORTED

    all_five = (
        ActionKind.READ_CODE,
        ActionKind.BRANCH_PATCH,
        ActionKind.RUN_TESTS,
        ActionKind.CREATE_PR,
        ActionKind.PUBLISH_DRAFT,
    )
    perms = MissionPermissions(mode=PermissionMode.BRANCH_ONLY, requested_actions=all_five)
    assert perms.requested_actions == all_five
    with pytest.raises(ValidationError):
        MissionPermissions(
            mode=PermissionMode.BRANCH_ONLY,
            requested_actions=(ActionKind.READ_CODE, ActionKind.PUBLISH_DRAFT),
        )
    with pytest.raises(ValidationError):
        MissionPermissions(
            mode=PermissionMode.READ_ONLY,
            requested_actions=(ActionKind.READ_CODE, ActionKind.PUBLISH_DRAFT),
        )

    ready = sample_view(MissionState.READY_TO_DELIVER)
    spec = ready.spec.model_copy(update={"permissions": perms})
    spec = type(spec).model_validate(spec.model_dump(mode="python"))
    with pytest.raises(ValidationError):
        type(spec).model_validate(
            {**spec.model_dump(mode="python"), "delivery": DeliveryKind.REPORT}
        )

    warrant = sample_warrant(spec, now=MISSION_NOW)
    _validate_warrant(spec, 1, warrant, MISSION_NOW)
    without_create = warrant.model_copy(
        update={"scope": warrant.scope.model_copy(update={"actions": (ActionKind.PUBLISH_DRAFT,)})}
    )
    with pytest.raises(MissionError) as exc:
        _validate_warrant(spec, 1, without_create, MISSION_NOW)
    assert exc.value.code is MissionErrorCode.WARRANT_INVALID
    report_spec = spec.model_copy(update={"delivery": DeliveryKind.REPORT})
    with pytest.raises(MissionError) as exc:
        _validate_warrant(report_spec, 1, warrant, MISSION_NOW)
    assert exc.value.code is MissionErrorCode.WARRANT_INVALID

    ready = ready.model_copy(update={"spec": spec, "warrant": warrant})
    facts = facts_for(ready, MissionState.DELIVERING)
    with pytest.raises(MissionError) as exc:
        apply_transition(ready, MissionState.DELIVERING, facts, MISSION_NOW)
    assert exc.value.code is MissionErrorCode.GATE_DENIED

    run = warrant.principal
    assert not _allowed_acl(
        {(run.type.value, run.id): {"create_pr"}}, run, (ActionKind.PUBLISH_DRAFT,)
    )
    assert not _allowed_acl(
        {(run.type.value, run.id): {"publish_branch"}}, run, (ActionKind.PUBLISH_DRAFT,)
    )
    assert _allowed_acl(
        {(run.type.value, run.id): {"publish_branch", "create_pr"}},
        run,
        (ActionKind.CREATE_PR, ActionKind.PUBLISH_DRAFT),
    )


async def test_publish_draft_scope_target_evidence_and_mandatory_approval():
    request, state, owner, reviewer = fixture(ActionKind.PUBLISH_DRAFT)

    only_publish = state.snapshot.warrant.model_copy(
        update={
            "scope": state.snapshot.warrant.scope.model_copy(
                update={"actions": (ActionKind.PUBLISH_DRAFT,)}
            )
        }
    )
    assert result(request, changed_snapshot(state, warrant=only_publish)).reason_code is (
        ReasonCode.SCOPE_EXCEEDED
    )
    no_publish_in_org = state.snapshot.charter.organization_scope.model_copy(
        update={"actions": (ActionKind.READ_CODE, ActionKind.CREATE_PR)}
    )
    narrowed_charter = state.snapshot.charter.model_copy(
        update={"organization_scope": no_publish_in_org}
    )
    assert result(request, changed_snapshot(state, charter=narrowed_charter)).reason_code is (
        ReasonCode.SCOPE_EXCEEDED
    )
    proposed = only_publish.model_copy(update={"status": WarrantStatus.PROPOSED})
    elig_snap = state.snapshot.model_copy(
        update={"authenticated_principal": owner, "warrant": None}
    )
    assert (
        evaluate_eligibility(
            EligibilityRequest(principal=owner, proposed_warrant=proposed), elig_snap, now=NOW
        ).reason_code
        is ReasonCode.SCOPE_EXCEEDED
    )

    bad_branch, bad_state = changed_request(request, state, target_branch=None)
    assert result(bad_branch, bad_state).reason_code is ReasonCode.TARGET_MISMATCH
    no_art, no_art_state = changed_request(request, state, artifact_digest=None)
    assert result(no_art, no_art_state).reason_code is ReasonCode.TARGET_MISMATCH
    no_paths, no_paths_state = changed_request(request, state, paths=())
    assert result(no_paths, no_paths_state).reason_code is ReasonCode.UNSAFE_PATH
    no_ev = state.model_copy(
        update={"facts": state.facts.model_copy(update={"evidence_ready": False})}
    )
    assert result(request, no_ev).outcome is DecisionOutcome.REQUIRE_EVIDENCE

    pending = result(request, state)
    assert pending.outcome is DecisionOutcome.REQUIRE_APPROVAL
    assert pending.reason_code is ReasonCode.APPROVAL_REQUIRED
    assert pending.binding.action_kind is ActionKind.PUBLISH_DRAFT
    assert pending.binding.risk is RiskClass.R1

    create_req, create_state, *_ = fixture(ActionKind.CREATE_PR)
    create_state = create_state.model_copy(
        update={"facts": create_state.facts.model_copy(update={"required_approvals": 1})}
    )
    wrong_approval = approval_for(create_req, create_state, owner)
    assert (
        result(request, state.model_copy(update={"approvals": (wrong_approval,)})).outcome
        is DecisionOutcome.REQUIRE_APPROVAL
    )

    approval1 = approval_for(request, state, owner)
    store = FakeAtomicStore(state.model_copy(update={"approvals": (approval1,)}))
    gateway = GatewayAuthorizer(store, clock=lambda: NOW)
    first = await gateway.authorize(request)
    assert first.permit is not None
    assert first.decision.approval_ids == (approval1.id,)
    assert await gateway.claim_for_execution(request, first.permit)
    second = await gateway.authorize(request)
    assert second.permit is None
    assert second.decision.outcome is DecisionOutcome.REQUIRE_APPROVAL

    dual_state = state.model_copy(
        update={
            "facts": state.facts.model_copy(update={"required_approvals": 2}),
            "approvals": (approval1,),
        }
    )
    assert result(request, dual_state).outcome is DecisionOutcome.REQUIRE_APPROVAL
    approval2 = approval_for(request, dual_state, reviewer)
    allowed = result(request, dual_state.model_copy(update={"approvals": (approval1, approval2)}))
    assert allowed.outcome is DecisionOutcome.ALLOW
    assert allowed.approval_ids == (approval1.id, approval2.id)
