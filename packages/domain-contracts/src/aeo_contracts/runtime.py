"""Bounded native runtime contracts; no prompt or credential in persisted metadata."""

from enum import StrEnum
from typing import Annotated
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from aeo_contracts.budgets import Unit
from aeo_contracts.governance import DataClass, Digest, FrozenContract, Principal, Version
from aeo_contracts.providers import ProbeReason, ProviderName, ProviderProbeResult, ProviderProfile

MAX_REQUEST_BYTES = 131072
MAX_TOOL_ARGUMENT_BYTES = 8192
MAX_TOOL_RESULT_BYTES = 16384
MAX_TOOLS = 16
MAX_TURNS = 64
TokenCount = Annotated[int, Field(strict=True, ge=0, le=10_000_000)]
ToolName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")]


class RuntimeBinding(FrozenContract):
    """Trusted scheduler identity and immutable mission/profile version pins."""

    run_id: UUID
    mission_id: UUID
    goal_id: UUID
    goal_version: Version
    asset_id: UUID
    principal: Principal
    plan_version: Version
    warrant_version: Version
    policy_version: Version
    authority_epoch: Version
    provider_id: ProviderName
    provider_version: Version
    profile_digest: Digest
    resource_lease_id: UUID | None = None
    resource_lease_fence: Version | None = None

    @model_validator(mode="after")
    def paired_resource_fence(self):
        if (self.resource_lease_id is None) != (self.resource_lease_fence is None):
            raise ValueError("Resource lease ID and fence must be supplied together")
        return self

    @property
    def tenant_id(self) -> UUID:
        return self.principal.tenant_id


class InvocationGrant(FrozenContract):
    """Operator-approved model egress and pricing ceiling, not an agent input."""

    tenant_id: UUID
    mission_id: UUID
    asset_id: UUID
    principal_id: UUID
    profile_digest: Digest
    authority_epoch: Version
    allowed_data_classes: tuple[DataClass, ...] = Field(min_length=1, max_length=2)
    region: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,40}$")]
    retention_policy_digest: Digest
    contract_approved: Annotated[bool, Field(strict=True)]
    expires_at: AwareDatetime
    # Conservative per-request monetary hold. Provider-reported usage is not billing.
    max_cost_microusd_per_request: Unit
    input_price_microusd_per_million: Unit
    output_price_microusd_per_million: Unit
    max_input_tokens: Annotated[int, Field(strict=True, ge=1, le=131072)]
    max_output_tokens: Annotated[int, Field(strict=True, ge=1, le=4096)]
    max_request_bytes: Annotated[int, Field(strict=True, ge=1024, le=MAX_REQUEST_BYTES)]
    max_model_requests: Annotated[int, Field(strict=True, ge=1, le=MAX_TURNS)]
    max_steps: Annotated[int, Field(strict=True, ge=1, le=128)]
    max_elapsed_seconds: Annotated[int, Field(strict=True, ge=1, le=3600)]
    price_version: Version

    @model_validator(mode="after")
    def conservative_scope(self):
        if len(set(self.allowed_data_classes)) != len(self.allowed_data_classes) or not set(
            self.allowed_data_classes
        ) <= {DataClass.PUBLIC, DataClass.INTERNAL}:
            raise ValueError("Only unique public/internal egress classes are supported")
        # Conservative ceiling based on owner-pinned price and token caps.
        ceiling = (
            self.max_input_tokens * self.input_price_microusd_per_million
            + self.max_output_tokens * self.output_price_microusd_per_million
            + 999999
        ) // 1000000
        if self.max_cost_microusd_per_request < ceiling:
            raise ValueError("Per-request reservation must cover the configured price ceiling")
        return self


class ApprovedProvider(FrozenContract):
    """Protected operator record of profile, probe and invocation grant."""

    profile: ProviderProfile
    probe: ProviderProbeResult
    grant: InvocationGrant

    @model_validator(mode="after")
    def probe_scope(self):
        from aeo_contracts.governance import contract_digest

        if (
            self.profile.tenant_id != self.grant.tenant_id
            or self.probe.tenant_id != self.profile.tenant_id
            or self.probe.profile_id != self.profile.id
            or self.probe.profile_version != self.profile.version
            or self.probe.reason != ProbeReason.VERIFIED
            or not self.probe.native_tool_calls
            or self.grant.profile_digest != contract_digest(self.profile)
            or not self.grant.contract_approved
        ):
            raise ValueError("Provider capability and contract are not approved for this profile")
        return self


class RuntimeTask(BaseModel):
    """Transient task data from trusted scoped context assembly, never persisted."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    data_class: DataClass
    context: Annotated[str, StringConstraints(min_length=1, max_length=MAX_REQUEST_BYTES)] = Field(
        repr=False
    )


class RuntimeToolOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    data_class: DataClass
    content: Annotated[str, StringConstraints(min_length=1, max_length=MAX_TOOL_RESULT_BYTES)] = (
        Field(repr=False)
    )


class ObservedUsage(FrozenContract):
    """Provider self-reported tokens, not authenticated billing."""

    prompt_tokens: TokenCount
    completion_tokens: TokenCount
    total_tokens: TokenCount

    @model_validator(mode="after")
    def reconcile(self):
        if self.total_tokens != self.prompt_tokens + self.completion_tokens:
            raise ValueError("Token usage does not reconcile")
        return self


class RuntimeReason(StrEnum):
    CANDIDATE = "candidate"
    AUTHORITY_DENIED = "authority_denied"
    CREDENTIAL_DENIED = "credential_denied"
    EGRESS_DENIED = "egress_denied"
    BUDGET_DENIED = "budget_denied"
    BUDGET_OVERRUN = "budget_overrun"
    RECONCILIATION_REQUIRED = "reconciliation_required"
    LIMIT_REACHED = "limit_reached"
    TIMEOUT = "timeout"
    PROVIDER_FAILED = "provider_failed"
    INVALID_RESPONSE = "invalid_response"
    UNKNOWN_TOOL = "unknown_tool"
    INVALID_TOOL_ARGUMENTS = "invalid_tool_arguments"
    DUPLICATE_CALL = "duplicate_call"
    NO_PROGRESS = "no_progress"
    TOOL_DENIED = "tool_denied"
    TOOL_FAILED = "tool_failed"
    AUDIT_UNAVAILABLE = "audit_unavailable"
    CANCELLED = "cancelled"


class RuntimeOutcome(BaseModel):
    """Only a candidate, never a verified artifact or completed mission."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    run_id: UUID
    reason: RuntimeReason
    requests: Annotated[int, Field(strict=True, ge=0, le=MAX_TURNS)]
    steps: Annotated[int, Field(strict=True, ge=0, le=128)]
    candidate: Annotated[str, StringConstraints(max_length=262144)] | None = Field(
        default=None, repr=False
    )

    @model_validator(mode="after")
    def candidate_only(self):
        if (self.reason == RuntimeReason.CANDIDATE) != bool(self.candidate):
            raise ValueError("Only a successful candidate may include transient content")
        return self
