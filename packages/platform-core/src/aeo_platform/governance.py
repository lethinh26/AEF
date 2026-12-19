"""Pure fail-closed policy decision point and transactional gateway boundary.

An ALLOW from the evaluator is advisory. Only a committed, live-claimed permit
can authorize a tool. This module provides no tool execution or credential path.
"""

import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from fnmatch import fnmatchcase
from typing import Protocol
from uuid import UUID, uuid4

from aeo_contracts.governance import (
    DRAFT_ACTIONS,
    ActionBinding,
    ActionKind,
    ActionPermit,
    ActionRequest,
    ActionState,
    AuthorizationResult,
    AutonomyLevel,
    ControlMode,
    DecisionOutcome,
    EligibilityRequest,
    Environment,
    PermitClaimDenial,
    PolicyDecision,
    PolicyPhase,
    PolicySnapshot,
    Principal,
    PrincipalType,
    ReasonCode,
    RiskClass,
    ScopeGrant,
    Warrant,
    WarrantStatus,
    contract_digest,
    is_current,
)

_READ = {ActionKind.READ_CODE}
_BRANCH = {
    ActionKind.BRANCH_PATCH,
    ActionKind.RUN_TESTS,
    ActionKind.CREATE_PR,
    ActionKind.PUBLISH_DRAFT,
}
_APPROVAL = {ActionKind.MERGE_PROTECTED, ActionKind.DEPLOY_STAGING}
_SUPPORTED = _READ | _BRANCH | _APPROVAL
_ARTIFACT_REQUIRED = DRAFT_ACTIONS | {
    ActionKind.MERGE_PROTECTED,
    ActionKind.DEPLOY_STAGING,
}
_MAX_PERMIT_TTL = timedelta(seconds=30)
_SAFE_PATH = re.compile(r"^[A-Za-z0-9_.@/ -]+$")
_RESERVED_WINDOWS = re.compile(r"^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", re.I)


def _now() -> datetime:
    return datetime.now(UTC)


def _minimum_risk(kind: ActionKind) -> RiskClass:
    if kind in _READ:
        return RiskClass.R0
    if kind in _BRANCH:
        return RiskClass.R1
    return RiskClass.R2


def _minimum_autonomy(kind: ActionKind) -> AutonomyLevel:
    if kind in _READ:
        return AutonomyLevel.A0
    if kind in _BRANCH:
        return AutonomyLevel.A2
    return AutonomyLevel.A3


def _environments(kind: ActionKind) -> set[Environment]:
    if kind in _READ:
        return {Environment.SANDBOX, Environment.STAGING}
    if kind in _BRANCH:
        return {Environment.SANDBOX}
    return {Environment.STAGING}


def _narrower(child: ScopeGrant, parent: ScopeGrant) -> bool:
    return (
        set(child.asset_ids) <= set(parent.asset_ids)
        and set(child.actions) <= set(parent.actions)
        and set(child.environments) <= set(parent.environments)
        and set(child.data_classes) <= set(parent.data_classes)
        and set(child.base_branches) <= set(parent.base_branches)
        and child.max_risk.rank <= parent.max_risk.rank
        and child.max_autonomy.rank <= parent.max_autonomy.rank
    )


def _valid_branch(branch: str | None) -> bool:
    if not branch or not re.fullmatch(r"[A-Za-z0-9_./-]+", branch):
        return False
    if ".." in branch or branch.startswith("-") or branch.endswith("."):
        return False
    return all(
        segment and not segment.startswith(".") and not segment.endswith(".lock")
        for segment in branch.split("/")
    )


def _valid_path(path: str) -> bool:
    # Additional lexical defense. It does NOT prove a real path is inside the sandbox.
    return bool(_SAFE_PATH.fullmatch(path)) and all(
        segment not in {"", ".", ".."}
        and not segment.endswith((".", " "))
        and not segment.startswith(" ")
        and not _RESERVED_WINDOWS.match(segment)
        for segment in path.split("/")
    )


def _secret_path(path: str) -> bool:
    return any(
        part.casefold() == ".git" or part.casefold().startswith(".env") for part in path.split("/")
    )


def _protected(path: str, patterns: tuple[str, ...]) -> bool:
    # Match case-insensitively, including protected directories and their descendants.
    lower = path.casefold()
    parts = lower.split("/")
    ancestors = ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]
    for pattern in patterns:
        normalized = pattern.replace("\\", "/").casefold().rstrip("/")
        segments = normalized.split("/")
        if (
            not normalized
            or ":" in normalized
            or any(segment in {"", ".", ".."} for segment in segments)
        ):
            return True  # malformed trusted policy is fail-closed
        if any(fnmatchcase(candidate, normalized) for candidate in ancestors):
            return True
        # A recursive glob matches zero directories too, e.g. **/secret.json
        # protects the root-level file as well as deeply nested copies.
        positions = {0}
        for segment in segments:
            if not positions:
                break
            if segment == "**":
                positions = set(range(min(positions), len(parts) + 1))
            else:
                positions = {
                    index + 1
                    for index in positions
                    if index < len(parts) and fnmatchcase(parts[index], segment)
                }
        if positions:
            return True
        if normalized.endswith("/**") and normalized[:-3] in ancestors:
            return True
        # An adapter can resolve a directory into descendants; don't approve an
        # operation on an ancestor of a protected pattern before that resolution.
        literal_prefix = re.split(r"[*?\[]", normalized, maxsplit=1)[0].rstrip("/")
        if literal_prefix.startswith(lower + "/"):
            return True
    return False


def _control_denial(
    snapshot: PolicySnapshot,
    principal: Principal,
    warrant: Warrant,
    has_side_effect: bool,
) -> ReasonCode | None:
    reasons = {
        ControlMode.REVOKE: ReasonCode.REVOKED,
        ControlMode.STOP: ReasonCode.STOPPED,
        ControlMode.QUARANTINE: ReasonCode.QUARANTINED,
        ControlMode.FREEZE_WRITE: ReasonCode.FROZEN,
    }
    # Hard stops dominate write-only freeze, independent of input ordering.
    for mode in reasons:
        for control in snapshot.controls:
            scope = control.scope
            if control.mode is not mode:
                continue
            if mode is ControlMode.FREEZE_WRITE and not has_side_effect:
                continue
            if (
                (scope.tenant_id is None or scope.tenant_id == principal.tenant_id)
                and (scope.goal_id is None or scope.goal_id == warrant.goal_id)
                and (scope.mission_id is None or scope.mission_id == warrant.id)
                and (scope.asset_id is None or scope.asset_id == snapshot.asset_acl.asset_id)
                and (
                    scope.principal_id is None
                    or scope.principal_id in {principal.id, warrant.principal.id}
                )
            ):
                return reasons[mode]
    return None


def _common_denial(
    snapshot: PolicySnapshot,
    principal: Principal,
    warrant: Warrant,
    now: datetime,
    has_side_effect: bool,
) -> ReasonCode | None:
    charter = snapshot.charter
    acl = snapshot.asset_acl
    scope = warrant.scope
    if snapshot.authenticated_principal != principal:
        return ReasonCode.UNAUTHENTICATED
    if (
        len(
            {
                principal.tenant_id,
                charter.tenant_id,
                acl.tenant_id,
                warrant.tenant_id,
                warrant.principal.tenant_id,
            }
        )
        != 1
    ):
        return ReasonCode.TENANT_MISMATCH
    if now >= snapshot.valid_until:
        return ReasonCode.SNAPSHOT_EXPIRED
    if not (charter.organization_active and charter.goal_active and charter.owner_active):
        return ReasonCode.CHARTER_INACTIVE
    if (
        warrant.goal_id != charter.goal_id
        or warrant.goal_version != charter.goal_version
        or warrant.policy_version != snapshot.policy_version
    ):
        return ReasonCode.VERSION_MISMATCH
    if warrant.status is WarrantStatus.REVOKED or not is_current(
        warrant.valid_from, warrant.expires_at, now
    ):
        return ReasonCode.WARRANT_INVALID
    if reason := _control_denial(snapshot, principal, warrant, has_side_effect):
        return reason
    if (
        principal.id not in acl.authorized_principals
        or warrant.principal.id not in acl.authorized_principals
    ):
        return ReasonCode.ACCESS_DENIED
    if (
        scope.asset_ids != (acl.asset_id,)
        or not scope.actions
        or not scope.environments
        or acl.data_class not in scope.data_classes
        or not _narrower(scope, charter.organization_scope)
        or not _narrower(scope, charter.goal_scope)
        or not _narrower(scope, acl.scope)
        or (ActionKind.PUBLISH_DRAFT in scope.actions and ActionKind.CREATE_PR not in scope.actions)
    ):
        return ReasonCode.SCOPE_EXCEEDED
    if not set(scope.actions) <= _SUPPORTED or set(scope.actions) & set(warrant.forbidden_actions):
        return ReasonCode.ACTION_FORBIDDEN
    if Environment.PRODUCTION in scope.environments:
        return ReasonCode.ACTION_FORBIDDEN
    if any(
        scope.max_risk.rank < _minimum_risk(kind).rank
        or scope.max_autonomy.rank < _minimum_autonomy(kind).rank
        or not set(scope.environments) & _environments(kind)
        for kind in scope.actions
    ):
        return ReasonCode.SCOPE_EXCEEDED
    if set(scope.actions) & (_BRANCH | _APPROVAL):
        if not _valid_branch(warrant.branch) or not warrant.branch.startswith("aeo/"):
            return ReasonCode.TARGET_MISMATCH
    if set(scope.actions) & (DRAFT_ACTIONS | {ActionKind.MERGE_PROTECTED}):
        if warrant.base_branch is None or warrant.base_branch == warrant.branch:
            return ReasonCode.TARGET_MISMATCH
    if warrant.base_branch is not None and (
        not _valid_branch(warrant.base_branch) or warrant.base_branch not in scope.base_branches
    ):
        return ReasonCode.TARGET_MISMATCH
    return None


def _eligibility_decision(
    request: EligibilityRequest,
    snapshot: PolicySnapshot | None,
    now: datetime,
    outcome: DecisionOutcome,
    reason: ReasonCode,
) -> PolicyDecision:
    warrant = request.proposed_warrant
    assets = warrant.scope.asset_ids
    expiry = (
        min(snapshot.valid_until, warrant.expires_at)
        if outcome is DecisionOutcome.ALLOW and snapshot is not None
        else None
    )
    return PolicyDecision(
        decision_id=uuid4(),
        phase=PolicyPhase.ELIGIBILITY,
        evaluated_at=now,
        outcome=outcome,
        reason_code=reason,
        principal=request.principal,
        tenant_id=request.principal.tenant_id,
        goal_id=warrant.goal_id,
        mission_id=warrant.id,
        asset_id=assets[0] if len(assets) == 1 else None,
        action_digest=contract_digest(request),
        action_kind=None,
        policy_version=snapshot.policy_version if snapshot is not None else None,
        authority_epoch=snapshot.authority_epoch if snapshot is not None else None,
        expires_at=expiry,
    )


def evaluate_eligibility(
    request: EligibilityRequest, snapshot: PolicySnapshot | None, *, now: datetime
) -> PolicyDecision:
    """D-01: check a proposed warrant against authoritative charter and ACL.

    The caller must persist the decision and recheck current authority when
    activating the warrant. This never creates or activates a warrant.
    """
    warrant = request.proposed_warrant
    outcome = DecisionOutcome.DENY
    if snapshot is None:
        reason = ReasonCode.AUTHORITY_UNAVAILABLE
    elif warrant.status is not WarrantStatus.PROPOSED:
        reason = ReasonCode.WARRANT_INVALID
    elif reason := _common_denial(
        snapshot, request.principal, warrant, now, bool(set(warrant.scope.actions) - _READ)
    ):
        pass
    elif not snapshot.charter.source_fresh and set(warrant.scope.actions) - _READ:
        outcome, reason = DecisionOutcome.REQUIRE_EVIDENCE, ReasonCode.EVIDENCE_REQUIRED
    else:
        outcome, reason = DecisionOutcome.ALLOW, ReasonCode.ALLOWED
    return _eligibility_decision(request, snapshot, now, outcome, reason)


def _action_decision(
    request: ActionRequest,
    snapshot: PolicySnapshot | None,
    now: datetime,
    outcome: DecisionOutcome,
    reason: ReasonCode,
    *,
    binding: ActionBinding | None = None,
    expires_at: datetime | None = None,
    approval_ids: tuple[UUID, ...] = (),
) -> PolicyDecision:
    return PolicyDecision(
        decision_id=uuid4(),
        phase=PolicyPhase.ACTION,
        evaluated_at=now,
        outcome=outcome,
        reason_code=reason,
        principal=request.principal,
        tenant_id=request.principal.tenant_id,
        goal_id=request.goal_id,
        mission_id=request.mission_id,
        asset_id=request.target.asset_id,
        action_digest=contract_digest(request),
        action_kind=request.target.kind,
        policy_version=snapshot.policy_version if snapshot is not None else None,
        authority_epoch=snapshot.authority_epoch if snapshot is not None else None,
        binding=binding,
        expires_at=expires_at,
        approval_ids=approval_ids,
    )


def _binding(
    request: ActionRequest, snapshot: PolicySnapshot, warrant: Warrant, risk: RiskClass
) -> ActionBinding:
    return ActionBinding(
        tenant_id=request.principal.tenant_id,
        goal_id=warrant.goal_id,
        goal_version=warrant.goal_version,
        mission_id=warrant.id,
        principal_id=request.principal.id,
        asset_id=request.target.asset_id,
        action_kind=request.target.kind,
        environment=request.target.environment,
        request_digest=contract_digest(request),
        artifact_digest=request.target.artifact_digest,
        risk=risk,
        warrant_version=warrant.version,
        plan_version=warrant.plan_version,
        policy_version=snapshot.policy_version,
        authority_epoch=snapshot.authority_epoch,
    )


def evaluate_action(
    request: ActionRequest, state: ActionState | None, *, now: datetime
) -> PolicyDecision:
    """M-04/S-03/S-06 policy evaluation; ALLOW is not an execution permit."""
    snapshot = state.snapshot if state is not None else None

    def deny(reason: ReasonCode) -> PolicyDecision:
        return _action_decision(request, snapshot, now, DecisionOutcome.DENY, reason)

    if state is None or snapshot is None:
        return deny(ReasonCode.AUTHORITY_UNAVAILABLE)
    warrant = snapshot.warrant
    target = request.target
    kind = target.kind
    facts = state.facts
    if warrant is None or warrant.status is not WarrantStatus.ACTIVE:
        return deny(ReasonCode.WARRANT_INVALID)
    if warrant.id != request.mission_id or warrant.principal != request.principal:
        return deny(ReasonCode.WARRANT_INVALID)
    if (
        request.goal_id != warrant.goal_id
        or request.warrant_version != warrant.version
        or request.plan_version != warrant.plan_version
        or request.policy_version != snapshot.policy_version
    ):
        return deny(ReasonCode.VERSION_MISMATCH)
    if reason := _common_denial(snapshot, request.principal, warrant, now, kind not in _READ):
        return deny(reason)
    if kind not in _SUPPORTED or target.environment is Environment.PRODUCTION:
        return deny(ReasonCode.ACTION_FORBIDDEN)
    if kind not in warrant.scope.actions or kind in warrant.forbidden_actions:
        return deny(ReasonCode.SCOPE_EXCEEDED)
    if kind is ActionKind.PUBLISH_DRAFT and (
        ActionKind.CREATE_PR not in warrant.scope.actions
        or ActionKind.CREATE_PR in warrant.forbidden_actions
    ):
        return deny(ReasonCode.SCOPE_EXCEEDED)
    if (
        target.asset_id != snapshot.asset_acl.asset_id
        or target.base_commit != warrant.base_commit
        or target.environment not in warrant.scope.environments
        or target.environment not in _environments(kind)
    ):
        return deny(ReasonCode.TARGET_MISMATCH)
    if kind in _READ:
        if target.branch is not None and target.branch not in {warrant.branch, warrant.base_branch}:
            return deny(ReasonCode.TARGET_MISMATCH)
    elif target.branch != warrant.branch:
        return deny(ReasonCode.TARGET_MISMATCH)
    if kind in (DRAFT_ACTIONS | {ActionKind.MERGE_PROTECTED}):
        if target.target_branch != warrant.base_branch:
            return deny(ReasonCode.TARGET_MISMATCH)
    elif target.target_branch is not None:
        return deny(ReasonCode.TARGET_MISMATCH)
    if target.branch is not None and not _valid_branch(target.branch):
        return deny(ReasonCode.TARGET_MISMATCH)
    if kind in _ARTIFACT_REQUIRED and target.artifact_digest is None:
        return deny(ReasonCode.TARGET_MISMATCH)
    if facts.request_digest != contract_digest(request) or not facts.tool_args_validated:
        return deny(ReasonCode.INVALID_TOOL_ARGS)
    if (
        (
            kind in ({ActionKind.READ_CODE, ActionKind.BRANCH_PATCH} | _ARTIFACT_REQUIRED)
            and not target.paths
        )
        or not facts.canonical_paths_verified
        or any(not _valid_path(path) or _secret_path(path) for path in target.paths)
    ):
        return deny(ReasonCode.UNSAFE_PATH)
    if kind not in _READ and any(
        _protected(path, snapshot.asset_acl.protected_paths + warrant.protected_paths)
        for path in target.paths
    ):
        return deny(ReasonCode.PROTECTED_PATH)
    if kind not in _READ and not facts.sandbox_attested:
        return deny(ReasonCode.SANDBOX_UNVERIFIED)
    if not facts.data_policy_allowed:
        return deny(ReasonCode.DATA_POLICY_DENIED)
    if not facts.budget_available:
        return deny(ReasonCode.BUDGET_UNAVAILABLE)
    if not facts.lease_available:
        return deny(ReasonCode.LEASE_UNAVAILABLE)
    if not facts.rate_available:
        return deny(ReasonCode.RATE_LIMITED)

    risk = max(facts.risk, _minimum_risk(kind), key=lambda value: value.rank)
    if risk is RiskClass.R4:
        return deny(ReasonCode.ACTION_FORBIDDEN)
    if risk.rank > warrant.scope.max_risk.rank:
        return deny(ReasonCode.SCOPE_EXCEEDED)
    binding = _binding(request, snapshot, warrant, risk)
    if (kind not in _READ and not snapshot.charter.source_fresh) or (
        (risk.rank >= RiskClass.R2.rank or kind is ActionKind.PUBLISH_DRAFT)
        and not facts.evidence_ready
    ):
        return _action_decision(
            request,
            snapshot,
            now,
            DecisionOutcome.REQUIRE_EVIDENCE,
            ReasonCode.EVIDENCE_REQUIRED,
            binding=binding,
        )

    required = max(
        facts.required_approvals,
        int(risk.rank >= RiskClass.R2.rank or kind is ActionKind.PUBLISH_DRAFT),
    )
    # Independent approvers, current ACL, same exact binding, unused, unexpired.
    valid = {}
    if required:
        for approval in state.approvals:
            approver = approval.approver
            if (
                approval.binding == binding
                and approver.type is PrincipalType.HUMAN_USER
                and approver.tenant_id == request.principal.tenant_id
                and approver.id != request.principal.id
                and approver.id in snapshot.asset_acl.human_approvers
                and approval.consumed_at is None
                and is_current(approval.approved_at, approval.expires_at, now)
            ):
                valid.setdefault(approver.id, approval)
    if len(valid) < required:
        return _action_decision(
            request,
            snapshot,
            now,
            DecisionOutcome.REQUIRE_APPROVAL,
            ReasonCode.APPROVAL_REQUIRED,
            binding=binding,
        )
    selected = list(valid.values())[:required]
    # Defensive check against corrupt duplicate approval IDs.
    if len({item.id for item in selected}) != len(selected):
        return deny(ReasonCode.AUTHORITY_CHANGED)
    expiry = min(
        snapshot.valid_until,
        warrant.expires_at,
        now + _MAX_PERMIT_TTL,
        *(approval.expires_at for approval in selected),
    )
    return _action_decision(
        request,
        snapshot,
        now,
        DecisionOutcome.ALLOW,
        ReasonCode.ALLOWED,
        binding=binding,
        expires_at=expiry,
        approval_ids=tuple(approval.id for approval in selected),
    )


class AtomicAuthorizationStore(Protocol):
    """Trusted production adapter contract; implement using a transactional store.

    State loading resolves authentication from the real session, never from LLM
    claims. It resolves the actual arguments, filesystem paths, risk, data flow,
    current charter/ACL/warrant, safety facts and approvals for this request.
    """

    async def load_action_state(self, request: ActionRequest) -> ActionState | None: ...

    async def commit_authorization(
        self,
        request: ActionRequest,
        state: ActionState | None,
        decision: PolicyDecision,
        permit: ActionPermit | None,
    ) -> bool:
        """Atomically append the decision; for allow, also persist unused permit.

        Before committing ALLOW, lock/compare current authority, active warrant,
        approval records (single use), expiry and live quota/lease/rate facts;
        reserve budget and consume selected approvals in the same transaction.
        Return False on any conflict with no partial grant. Denials are append-only.
        """
        ...

    async def claim_for_execution(self, request: ActionRequest, permit: ActionPermit) -> bool:
        """Atomically recheck exact persisted binding, current authority, version,
        expiry, revocation, quota/lease and live safety facts; claim permit once
        and record action intent before execution. Return False if any check fails.

        Re-resolve actual tool arguments/canonical paths at the PEP to avoid
        path substitution. Never accept a self-asserted permit or a replay.
        """
        ...

    async def append_claim_denial(self, denial: PermitClaimDenial) -> None:
        """Persist immutable denial metadata without granting execution."""
        ...


class GatewayAuthorizer:
    """Authorizes only through a trusted atomic store; does not execute tools."""

    def __init__(
        self, store: AtomicAuthorizationStore, *, clock: Callable[[], datetime] = _now
    ) -> None:
        self._store = store
        self._clock = clock

    async def authorize(self, request: ActionRequest) -> AuthorizationResult:
        state: ActionState | None = None
        try:
            loaded = await self._store.load_action_state(request)
            if loaded is not None and not isinstance(loaded, ActionState):
                raise TypeError("invalid authority state")
            state = loaded
            decision = evaluate_action(request, state, now=self._clock())
            permit = None
            if decision.outcome is DecisionOutcome.ALLOW:
                assert decision.binding is not None and decision.expires_at is not None
                permit = ActionPermit(
                    permit_id=uuid4(),
                    decision_id=decision.decision_id,
                    binding=decision.binding,
                    issued_at=decision.evaluated_at,
                    expires_at=decision.expires_at,
                )
            committed = await self._store.commit_authorization(request, state, decision, permit)
            if committed is True:
                if permit is None or self._clock() < permit.expires_at:
                    return AuthorizationResult(decision=decision, permit=permit)
            reason = ReasonCode.AUTHORITY_CHANGED
        except Exception:
            # Never return a usable permit on a timeout/unknown transaction result.
            reason = ReasonCode.AUTHORITY_UNAVAILABLE
        denial = _action_decision(
            request,
            state.snapshot if state is not None else None,
            self._clock(),
            DecisionOutcome.DENY,
            reason,
        )
        try:
            await self._store.commit_authorization(request, state, denial, None)
        except Exception:
            # If audit storage is down, the caller still receives DENY.
            pass
        return AuthorizationResult(decision=denial)

    async def claim_for_execution(self, request: ActionRequest, permit: ActionPermit) -> bool:
        """Check request binding and then ask the store to atomically claim it."""
        now = self._clock()
        reason = ReasonCode.PERMIT_INVALID
        try:
            if isinstance(permit, ActionPermit) and self._matches_request(request, permit):
                if not is_current(permit.issued_at, permit.expires_at, now):
                    reason = ReasonCode.PERMIT_EXPIRED
                elif await self._store.claim_for_execution(request, permit) is True:
                    if self._clock() < permit.expires_at:
                        return True
                    reason = ReasonCode.PERMIT_EXPIRED
                else:
                    reason = ReasonCode.PERMIT_REJECTED
        except Exception:
            reason = ReasonCode.AUTHORITY_UNAVAILABLE
        denial = PermitClaimDenial(
            event_id=uuid4(),
            permit_id=permit.permit_id if isinstance(permit, ActionPermit) else None,
            decision_id=permit.decision_id if isinstance(permit, ActionPermit) else None,
            principal=request.principal,
            mission_id=request.mission_id,
            asset_id=request.target.asset_id,
            request_digest=contract_digest(request),
            observed_at=self._clock(),
            reason_code=reason,
        )
        try:
            await self._store.append_claim_denial(denial)
        except Exception:
            pass
        return False

    @staticmethod
    def _matches_request(request: ActionRequest, permit: ActionPermit) -> bool:
        binding = permit.binding
        return (
            binding.request_digest == contract_digest(request)
            and binding.tenant_id == request.principal.tenant_id
            and binding.principal_id == request.principal.id
            and binding.goal_id == request.goal_id
            and binding.mission_id == request.mission_id
            and binding.asset_id == request.target.asset_id
            and binding.action_kind == request.target.kind
            and binding.environment == request.target.environment
            and binding.artifact_digest == request.target.artifact_digest
            and binding.warrant_version == request.warrant_version
            and binding.plan_version == request.plan_version
            and binding.policy_version == request.policy_version
        )
