"""Immutable governance contracts; only trusted service adapters may supply policy facts."""

from datetime import datetime
from enum import StrEnum
from hashlib import sha256
from json import dumps
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
CommitSHA = Annotated[str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
Version = Annotated[int, Field(strict=True, ge=1)]
NonEmpty = Annotated[str, Field(min_length=1, max_length=1024)]


class FrozenContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PrincipalType(StrEnum):
    HUMAN_USER = "human_user"
    SERVICE_WORKER = "service_worker"
    AGENT_RUN = "agent_run"
    CONNECTOR = "connector"


class ActionKind(StrEnum):
    READ_CODE = "git.read_file"
    BRANCH_PATCH = "sandbox.apply_patch"
    RUN_TESTS = "sandbox.run_tests"
    CREATE_PR = "git.create_pr"
    PUBLISH_DRAFT = "git.publish_branch_and_create_pr"
    MERGE_PROTECTED = "git.merge_protected"
    DEPLOY_STAGING = "deploy.staging"
    DEPLOY_PRODUCTION = "deploy.production"
    DELETE_DATABASE = "prod_delete_database"
    MODIFY_ROOT_IAM = "modify_iam_root"
    EXPORT_SECRETS = "export_secrets"
    HOST_SHELL = "host_shell_exec"
    EXTERNAL_NETWORK = "external_network_access"


DRAFT_ACTIONS = frozenset({ActionKind.CREATE_PR, ActionKind.PUBLISH_DRAFT})


class Environment(StrEnum):
    SANDBOX = "sandbox"
    STAGING = "staging"
    PRODUCTION = "production"


class DataClass(StrEnum):
    PUBLIC = "public"
    INTERNAL = "internal"
    CONFIDENTIAL = "confidential"
    RESTRICTED = "restricted"


class RiskClass(StrEnum):
    R0 = "R0"
    R1 = "R1"
    R2 = "R2"
    R3 = "R3"
    R4 = "R4"

    @property
    def rank(self) -> int:
        return int(self.value[1:])


class AutonomyLevel(StrEnum):
    A0 = "A0"
    A1 = "A1"
    A2 = "A2"
    A3 = "A3"
    A4 = "A4"
    A5 = "A5"

    @property
    def rank(self) -> int:
        return int(self.value[1:])


class WarrantStatus(StrEnum):
    PROPOSED = "PROPOSED"
    ACTIVE = "ACTIVE"
    REVOKED = "REVOKED"


class ControlMode(StrEnum):
    FREEZE_WRITE = "FREEZE_WRITE"
    STOP = "STOP"
    REVOKE = "REVOKE"
    QUARANTINE = "QUARANTINE"


class DecisionOutcome(StrEnum):
    ALLOW = "ALLOW"
    DENY = "DENY"
    REQUIRE_APPROVAL = "REQUIRE_APPROVAL"
    REQUIRE_EVIDENCE = "REQUIRE_EVIDENCE"


class PolicyPhase(StrEnum):
    ELIGIBILITY = "eligibility"
    ACTION = "action"


class ReasonCode(StrEnum):
    ALLOWED = "allowed"
    AUTHORITY_UNAVAILABLE = "authority_unavailable"
    AUTHORITY_CHANGED = "authority_changed"
    UNAUTHENTICATED = "unauthenticated"
    TENANT_MISMATCH = "tenant_mismatch"
    CHARTER_INACTIVE = "charter_inactive"
    SNAPSHOT_EXPIRED = "snapshot_expired"
    VERSION_MISMATCH = "version_mismatch"
    WARRANT_INVALID = "warrant_invalid"
    ACCESS_DENIED = "access_denied"
    SCOPE_EXCEEDED = "scope_exceeded"
    FROZEN = "frozen"
    STOPPED = "stopped"
    REVOKED = "revoked"
    QUARANTINED = "quarantined"
    ACTION_FORBIDDEN = "action_forbidden"
    TARGET_MISMATCH = "target_mismatch"
    UNSAFE_PATH = "unsafe_path"
    PROTECTED_PATH = "protected_path"
    INVALID_TOOL_ARGS = "invalid_tool_args"
    SANDBOX_UNVERIFIED = "sandbox_unverified"
    DATA_POLICY_DENIED = "data_policy_denied"
    BUDGET_UNAVAILABLE = "budget_unavailable"
    LEASE_UNAVAILABLE = "lease_unavailable"
    RATE_LIMITED = "rate_limited"
    EVIDENCE_REQUIRED = "evidence_required"
    APPROVAL_REQUIRED = "approval_required"
    PERMIT_INVALID = "permit_invalid"
    PERMIT_EXPIRED = "permit_expired"
    PERMIT_REJECTED = "permit_rejected"


class Principal(FrozenContract):
    id: UUID
    type: PrincipalType
    tenant_id: UUID


class ScopeGrant(FrozenContract):
    """An allowlist, not a list of exceptions to default allow."""

    asset_ids: tuple[UUID, ...]
    actions: tuple[ActionKind, ...]
    environments: tuple[Environment, ...]
    data_classes: tuple[DataClass, ...]
    base_branches: tuple[NonEmpty, ...]
    max_risk: RiskClass
    max_autonomy: AutonomyLevel


class Charter(FrozenContract):
    tenant_id: UUID
    goal_id: UUID
    goal_version: Version
    owner_id: UUID
    organization_active: bool = Field(strict=True)
    goal_active: bool = Field(strict=True)
    owner_active: bool = Field(strict=True)
    source_fresh: bool = Field(strict=True)
    organization_scope: ScopeGrant
    goal_scope: ScopeGrant


class AssetACL(FrozenContract):
    tenant_id: UUID
    asset_id: UUID
    authorized_principals: tuple[UUID, ...]
    human_approvers: tuple[UUID, ...]
    scope: ScopeGrant
    data_class: DataClass
    protected_paths: tuple[NonEmpty, ...] = ()


class Warrant(FrozenContract):
    id: UUID
    tenant_id: UUID
    goal_id: UUID
    goal_version: Version
    principal: Principal
    version: Version
    policy_version: Version
    plan_version: Version
    status: WarrantStatus
    valid_from: AwareDatetime
    expires_at: AwareDatetime
    scope: ScopeGrant
    base_commit: CommitSHA
    branch: NonEmpty | None = None
    base_branch: NonEmpty | None = None
    protected_paths: tuple[NonEmpty, ...] = ()
    forbidden_actions: tuple[ActionKind, ...] = ()

    @model_validator(mode="after")
    def validate_interval(self) -> "Warrant":
        if self.expires_at <= self.valid_from:
            raise ValueError("warrant expiry must follow its start")
        return self


class ControlScope(FrozenContract):
    """No selectors means global; multiple selectors are conjunctive."""

    tenant_id: UUID | None = None
    goal_id: UUID | None = None
    mission_id: UUID | None = None
    asset_id: UUID | None = None
    principal_id: UUID | None = None

    @model_validator(mode="after")
    def require_tenant_for_scoped_control(self) -> "ControlScope":
        if self.tenant_id is None and any(
            selector is not None
            for selector in (self.goal_id, self.mission_id, self.asset_id, self.principal_id)
        ):
            raise ValueError("non-global controls require tenant scope")
        return self


class GovernanceControl(FrozenContract):
    id: UUID
    mode: ControlMode
    scope: ControlScope


class PolicySnapshot(FrozenContract):
    """Authoritative state at evaluation. Never deserialize this from an agent/tool proposal.

    The authority epoch changes when relevant ACL, charter, controls, or safety policy
    changes. The store must compare it again atomically on authorization and execution.
    """

    policy_version: Version
    authority_epoch: Version
    valid_until: AwareDatetime
    authenticated_principal: Principal | None
    charter: Charter
    asset_acl: AssetACL
    controls: tuple[GovernanceControl, ...]
    warrant: Warrant | None = None


class EligibilityRequest(FrozenContract):
    principal: Principal
    proposed_warrant: Warrant


class ActionTarget(FrozenContract):
    kind: ActionKind
    asset_id: UUID
    environment: Environment
    # Digest computed by the trusted gateway from normalized, actual tool arguments.
    args_digest: Digest
    base_commit: CommitSHA
    branch: NonEmpty | None = None
    target_branch: NonEmpty | None = None
    paths: tuple[NonEmpty, ...] = ()
    artifact_digest: Digest | None = None


class ActionRequest(FrozenContract):
    principal: Principal
    mission_id: UUID
    goal_id: UUID
    warrant_version: Version
    plan_version: Version
    policy_version: Version
    target: ActionTarget


def _json_digest(value: object) -> str:
    canonical = dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )
    return "sha256:" + sha256(canonical.encode("ascii")).hexdigest()


def contract_digest(contract: FrozenContract) -> str:
    """Hash the normalized typed contract; no raw arguments in policy/audit records."""
    return _json_digest(contract.model_dump(mode="json"))


def digest_tool_arguments(arguments: dict[str, object]) -> str:
    """Digest normalized actual JSON args at the PEP, not a model-supplied digest.

    The adapter must validate the tool schema and reject duplicate JSON keys
    before invoking this helper. Do not persist raw arguments in policy records.
    """

    def validate(value: object) -> None:
        if type(value) is dict:
            for key, item in value.items():
                if type(key) is not str:
                    raise ValueError("tool argument keys must be strings")
                validate(item)
        elif type(value) is list:
            for item in value:
                validate(item)
        elif value is not None and type(value) not in (str, int, float, bool):
            raise ValueError("tool arguments must be JSON values")

    if type(arguments) is not dict:
        raise ValueError("tool arguments must be a JSON object")
    validate(arguments)
    return _json_digest(arguments)


class ActionFacts(FrozenContract):
    """Trusted, request-bound results of adapter checks; not self-attested model flags."""

    request_digest: Digest
    risk: RiskClass
    tool_args_validated: bool = Field(strict=True)
    canonical_paths_verified: bool = Field(strict=True)
    sandbox_attested: bool = Field(strict=True)
    data_policy_allowed: bool = Field(strict=True)
    budget_available: bool = Field(strict=True)
    lease_available: bool = Field(strict=True)
    rate_available: bool = Field(strict=True)
    evidence_ready: bool = Field(strict=True)
    required_approvals: Annotated[int, Field(strict=True, ge=0, le=16)]


class ActionBinding(FrozenContract):
    tenant_id: UUID
    goal_id: UUID
    goal_version: Version
    mission_id: UUID
    principal_id: UUID
    asset_id: UUID
    action_kind: ActionKind
    environment: Environment
    request_digest: Digest
    artifact_digest: Digest | None
    risk: RiskClass
    warrant_version: Version
    plan_version: Version
    policy_version: Version
    authority_epoch: Version


class ApprovalRecord(FrozenContract):
    """From the authenticated human approval service; not from request payloads."""

    id: UUID
    binding: ActionBinding
    approver: Principal
    approved_at: AwareDatetime
    expires_at: AwareDatetime
    single_use: Literal[True] = True
    consumed_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def validate_interval(self) -> "ApprovalRecord":
        if self.expires_at <= self.approved_at:
            raise ValueError("approval expiry must follow the approval")
        if self.consumed_at is not None and self.consumed_at < self.approved_at:
            raise ValueError("approval consumption cannot precede approval")
        return self


class ActionState(FrozenContract):
    snapshot: PolicySnapshot
    facts: ActionFacts
    approvals: tuple[ApprovalRecord, ...] = ()


class PolicyDecision(FrozenContract):
    """Append-only audit record: typed identifiers/digests only, no raw args or paths."""

    decision_id: UUID
    phase: PolicyPhase
    evaluated_at: AwareDatetime
    outcome: DecisionOutcome
    reason_code: ReasonCode
    principal: Principal
    tenant_id: UUID
    goal_id: UUID
    mission_id: UUID
    asset_id: UUID | None
    action_digest: Digest
    action_kind: ActionKind | None
    policy_version: Version | None
    authority_epoch: Version | None
    expires_at: AwareDatetime | None = None
    binding: ActionBinding | None = None
    approval_ids: tuple[UUID, ...] = ()

    @model_validator(mode="after")
    def validate_allow(self) -> "PolicyDecision":
        if (self.outcome is DecisionOutcome.ALLOW) != (self.reason_code is ReasonCode.ALLOWED):
            raise ValueError("allowed reason must agree with outcome")
        if self.outcome is DecisionOutcome.ALLOW:
            if self.expires_at is None or self.expires_at <= self.evaluated_at:
                raise ValueError("allow decisions require future expiry")
            if self.phase is PolicyPhase.ACTION and self.binding is None:
                raise ValueError("action allow requires binding")
        elif self.expires_at is not None or self.approval_ids:
            raise ValueError("non-allow decisions cannot grant expiry or approvals")
        return self


class ActionPermit(FrozenContract):
    permit_id: UUID
    decision_id: UUID
    binding: ActionBinding
    issued_at: AwareDatetime
    expires_at: AwareDatetime
    single_use: Literal[True] = True

    @model_validator(mode="after")
    def validate_interval(self) -> "ActionPermit":
        if self.expires_at <= self.issued_at:
            raise ValueError("permit expiry must follow issuance")
        return self


class ExecutionOutcome(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCEL_REQUESTED = "cancel_requested"
    RECONCILIATION_REQUIRED = "reconciliation_required"


class PermitClaimDenial(FrozenContract):
    """Append-only denial audit for invalid, expired or unclaimable permits."""

    event_id: UUID
    permit_id: UUID | None
    decision_id: UUID | None
    principal: Principal
    mission_id: UUID
    asset_id: UUID
    request_digest: Digest
    observed_at: AwareDatetime
    reason_code: Literal[
        ReasonCode.PERMIT_INVALID,
        ReasonCode.PERMIT_EXPIRED,
        ReasonCode.PERMIT_REJECTED,
        ReasonCode.AUTHORITY_UNAVAILABLE,
    ]


class ActionOutcomeAudit(FrozenContract):
    """Append after a permitted attempt; reconciliation creates a new record."""

    event_id: UUID
    decision_id: UUID
    permit_id: UUID
    binding: ActionBinding
    observed_at: AwareDatetime
    outcome: ExecutionOutcome
    result_digest: Digest | None = None


class AuthorizationResult(FrozenContract):
    decision: PolicyDecision
    permit: ActionPermit | None = None

    @model_validator(mode="after")
    def validate_permit(self) -> "AuthorizationResult":
        if (self.decision.outcome is DecisionOutcome.ALLOW) != (self.permit is not None):
            raise ValueError("gateway allow requires a committed permit")
        if self.permit is not None and (
            self.decision.phase is not PolicyPhase.ACTION
            or self.permit.decision_id != self.decision.decision_id
            or self.permit.binding != self.decision.binding
            or self.permit.expires_at != self.decision.expires_at
        ):
            raise ValueError("permit must match the action decision")
        return self


def is_current(valid_from: datetime, expires_at: datetime, now: datetime) -> bool:
    return valid_from <= now < expires_at
