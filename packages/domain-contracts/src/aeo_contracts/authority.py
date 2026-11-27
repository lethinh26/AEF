"""Durable authority configuration and trusted runtime facts.

Only authenticated operator services may publish policies. RuntimeFacts are
returned by an installed trusted adapter, never deserialized from tool input.
"""

from typing import Annotated
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from aeo_contracts.budgets import BudgetUnits
from aeo_contracts.governance import (
    ActionBinding,
    ActionKind,
    ApprovalRecord,
    DataClass,
    Digest,
    FrozenContract,
    GovernanceControl,
    PolicyDecision,
    RiskClass,
    ScopeGrant,
    Warrant,
)


class AssetPolicy(FrozenContract):
    asset_id: UUID
    scope: ScopeGrant
    data_class: DataClass
    protected_paths: tuple[Annotated[str, Field(min_length=1, max_length=512)], ...] = Field(
        max_length=100
    )
    # A policy may require approval even for otherwise low-risk actions.
    approval_actions: tuple[ActionKind, ...] = ()
    approval_count: Annotated[int, Field(strict=True, ge=1, le=2)] = 1

    @model_validator(mode="after")
    def validate_scope(self):
        if (
            self.scope.asset_ids != (self.asset_id,)
            or self.data_class not in self.scope.data_classes
        ):
            raise ValueError("asset policy must identify its exact asset and data class")
        if not set(self.approval_actions) <= set(self.scope.actions):
            raise ValueError("approval requirements must be within the scope")
        return self


class AuthorityPolicy(FrozenContract):
    organization_scope: ScopeGrant
    assets: tuple[AssetPolicy, ...] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def validate_assets(self):
        ids = [asset.asset_id for asset in self.assets]
        if len(set(ids)) != len(ids) or set(ids) != set(self.organization_scope.asset_ids):
            raise ValueError("policy requires unique explicit asset rules")
        for asset in self.assets:
            scope, parent = asset.scope, self.organization_scope
            if not (
                set(scope.actions) <= set(parent.actions)
                and set(scope.environments) <= set(parent.environments)
                and set(scope.data_classes) <= set(parent.data_classes)
                and set(scope.base_branches) <= set(parent.base_branches)
                and scope.max_risk.rank <= parent.max_risk.rank
                and scope.max_autonomy.rank <= parent.max_autonomy.rank
            ):
                raise ValueError("asset policy cannot expand organization scope")
        return self


class AuthorityStatus(FrozenContract):
    tenant_id: UUID
    policy_version: int | None
    authority_epoch: int
    controls: tuple[GovernanceControl, ...]


class EligibilityAuthorization(FrozenContract):
    decision: PolicyDecision
    warrant: Warrant | None = None


class RuntimeFacts(FrozenContract):
    """Verified facts for actual normalized args, from the installed PEP adapter."""

    request_digest: Digest
    args_digest: Digest
    observed_at: AwareDatetime
    expires_at: AwareDatetime
    risk: RiskClass
    tool_args_validated: Annotated[bool, Field(strict=True)]
    canonical_paths_verified: Annotated[bool, Field(strict=True)]
    sandbox_attested: Annotated[bool, Field(strict=True)]
    data_policy_allowed: Annotated[bool, Field(strict=True)]
    lease_available: Annotated[bool, Field(strict=True)]
    rate_available: Annotated[bool, Field(strict=True)]
    evidence_ready: Annotated[bool, Field(strict=True)]
    reservation: BudgetUnits

    @model_validator(mode="after")
    def valid_bound(self):
        if min(self.reservation.requests, self.reservation.steps, self.reservation.seconds) == 0:
            raise ValueError("runtime budget quote must include all hard resource bounds")
        return self


class PendingApproval(FrozenContract):
    decision_id: UUID
    operation_id: UUID
    binding: ActionBinding
    binding_digest: Digest
    expires_at: AwareDatetime
    approvals: tuple[ApprovalRecord, ...]
    rejected: bool


class ApprovalDecisionResult(FrozenContract):
    decision_id: UUID
    response_id: UUID
    approved: bool
    approval: ApprovalRecord | None
