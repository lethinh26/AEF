"""Typed scheduler inputs, immutable decision snapshots and fenced resource leases."""

from enum import StrEnum
from typing import Annotated
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from aeo_contracts.budgets import BudgetUnits
from aeo_contracts.governance import Digest, FrozenContract, Principal, RiskClass

Positive = Annotated[int, Field(strict=True, ge=1, le=2**31 - 1)]
Counter = Annotated[int, Field(strict=True, ge=0, le=2**31 - 1)]


class SchedulerConfig(FrozenContract):
    """Operator-owned capacity policy; all mission slots represent one worker."""

    mission_slots: Annotated[int, Field(strict=True, ge=1, le=100)]
    per_goal_slots: Annotated[int, Field(strict=True, ge=1, le=100)]
    emergency_slots: Annotated[int, Field(strict=True, ge=0, le=99)] = 0
    sandbox_slots: Annotated[int, Field(strict=True, ge=1, le=100)]
    ci_slots: Annotated[int, Field(strict=True, ge=1, le=100)]
    provider_slots: Annotated[int, Field(strict=True, ge=1, le=100)]
    lease_seconds: Annotated[int, Field(strict=True, ge=5, le=300)] = 30
    starvation_seconds: Annotated[int, Field(strict=True, ge=60, le=604800)] = 3600
    review_seconds: Annotated[int, Field(strict=True, ge=60, le=86400)] = 900
    admission_floor: BudgetUnits
    scheduler_workers: tuple[UUID, ...] = Field(default=(), max_length=20)

    @model_validator(mode="after")
    def validate_capacity(self):
        if (
            self.emergency_slots
            >= min(self.mission_slots, self.provider_slots, self.sandbox_slots, self.ci_slots)
            or self.per_goal_slots > self.mission_slots
            or min(
                self.admission_floor.requests,
                self.admission_floor.steps,
                self.admission_floor.seconds,
            )
            == 0
            or len(set(self.scheduler_workers)) != len(self.scheduler_workers)
        ):
            raise ValueError("invalid scheduler capacity or admission floor")
        return self


class EstimateBand(StrEnum):
    UNKNOWN = "unknown"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class PrioritySpec(FrozenContract):
    """Explicit authenticated operator estimate, not authority or measured value."""

    emergency: Annotated[bool, Field(strict=True)] = False
    priority: Annotated[int, Field(strict=True, ge=0, le=100)] = 0
    deadline: AwareDatetime | None = None
    dependencies: tuple[UUID, ...] = Field(default=(), max_length=20)
    benefit_band: EstimateBand = EstimateBand.UNKNOWN
    cost_band: EstimateBand = EstimateBand.UNKNOWN
    confidence_band: EstimateBand = EstimateBand.UNKNOWN

    @model_validator(mode="after")
    def unique_dependencies(self):
        if len(set(self.dependencies)) != len(self.dependencies):
            raise ValueError("duplicate mission dependency")
        return self


class RepoAccess(StrEnum):
    READ = "read"
    WRITE = "write"


class LeaseState(StrEnum):
    ALLOCATED = "allocated"
    ACTIVE = "active"
    RECONCILIATION_REQUIRED = "reconciliation_required"
    RELEASED = "released"


class ScheduleAction(StrEnum):
    ALLOCATE = "ALLOCATE"
    DEFER = "DEFER"
    WAIT = "WAIT"
    ESCALATE = "ESCALATE"
    DO_NOTHING = "DO_NOTHING"
    GATHER_EVIDENCE = "GATHER_EVIDENCE"


class ScheduleReason(StrEnum):
    SELECTED = "selected"
    NO_CANDIDATES = "no_candidates"
    CONFIG_UNAVAILABLE = "config_unavailable"
    AUTHORITY_DENIED = "authority_denied"
    EVIDENCE_REQUIRED = "evidence_required"
    OPPORTUNITY_STALE = "opportunity_stale"
    DEPENDENCY_UNMET = "dependency_unmet"
    LEASE_ALREADY_EXISTS = "lease_already_exists"
    BUDGET_UNAVAILABLE = "budget_unavailable"
    BUDGET_CAPACITY = "budget_capacity"
    REPO_CONFLICT = "repo_conflict"
    DUPLICATE_OPPORTUNITY = "duplicate_opportunity"
    GOAL_SHARE = "goal_share"
    SLOT_CAPACITY = "slot_capacity"
    EMERGENCY_RESERVE = "emergency_reserve"
    QUEUE_LIMIT = "queue_limit"
    TRANSITION_CONFLICT = "transition_conflict"
    LEASE_RECONCILIATION = "lease_reconciliation"
    STARVATION = "starvation"


class AccountCapacity(FrozenContract):
    account_id: UUID
    remaining: BudgetUnits


class OccupiedResource(FrozenContract):
    mission_id: UUID
    goal_id: UUID
    asset_id: UUID
    opportunity_id: UUID | None
    access: RepoAccess
    emergency: bool
    sandbox: bool
    ci: bool
    state: LeaseState


class ScheduleCandidate(FrozenContract):
    mission_id: UUID
    goal_id: UUID
    goal_version: Positive
    asset_id: UUID
    opportunity_id: UUID | None
    opportunity_version: Positive | None = None
    opportunity_digest: Digest | None = None
    owner_id: UUID
    mission_row_version: Positive
    plan_version: Positive
    warrant_version: Positive
    policy_version: Positive
    authority_epoch: Annotated[int, Field(strict=True, ge=1)] | None
    policy_decision_id: UUID | None
    spec_digest: Digest
    warrant_digest: Digest
    queued_at: AwareDatetime
    access: RepoAccess
    sandbox: bool
    ci: bool
    risk: RiskClass
    priority_version: Counter
    priority: PrioritySpec
    unresolved_dependencies: tuple[UUID, ...] = ()
    capacities: tuple[AccountCapacity, ...] = ()
    preflight_block: ScheduleReason | None = None

    @model_validator(mode="after")
    def capacity_is_explicit(self):
        if self.preflight_block is None and (
            len(self.capacities) != 3
            or len({item.account_id for item in self.capacities}) != 3
            or self.authority_epoch is None
            or self.policy_decision_id is None
        ):
            raise ValueError("eligible candidate needs three ledger capacities and live policy")
        return self


class QueueCursor(FrozenContract):
    queued_at: AwareDatetime
    mission_id: UUID


class PlanningSnapshot(FrozenContract):
    tenant_id: UUID
    observed_at: AwareDatetime
    config_version: Positive
    config: SchedulerConfig
    occupied: tuple[OccupiedResource, ...]
    candidates: tuple[ScheduleCandidate, ...] = Field(max_length=500)
    queue_truncated: bool = False
    scan_after: QueueCursor | None = None

    @model_validator(mode="after")
    def unique_missions(self):
        if len({item.mission_id for item in self.candidates}) != len(self.candidates) or len(
            {item.mission_id for item in self.occupied}
        ) != len(self.occupied):
            raise ValueError("duplicate mission in scheduler snapshot")
        return self


class CandidateDecision(FrozenContract):
    mission_id: UUID
    action: ScheduleAction
    reason: ScheduleReason
    queue_age_seconds: Counter
    rank: Positive
    # Capacity is simulated within this tick, not a persisted budget hold.
    budget_capacity_checked: bool
    lease_id: UUID | None = None
    mission_event_id: UUID | None = None


class PortfolioDecision(FrozenContract):
    id: UUID
    tenant_id: UUID
    operation_id: UUID
    actor: Principal
    decided_at: AwareDatetime
    review_after: AwareDatetime
    algorithm: str = "greedy-fenced-v1"
    snapshot: PlanningSnapshot | None
    input_digest: Digest
    supersedes: UUID | None
    outcomes: tuple[CandidateDecision, ...]
    selected_mission_ids: tuple[UUID, ...]
    none_reason: ScheduleReason | None
    # There is no budget reservation at this stage. Only slots/repo leases.
    budget_reserved: Annotated[bool, Field(strict=True)] = False

    @model_validator(mode="after")
    def validate_selection(self):
        selected = tuple(
            item.mission_id for item in self.outcomes if item.action is ScheduleAction.ALLOCATE
        )
        if self.budget_reserved or selected != self.selected_mission_ids:
            raise ValueError("decision must not misrepresent budget or selection")
        if any(
            (item.lease_id is None or item.mission_event_id is None)
            if item.action is ScheduleAction.ALLOCATE
            else (item.lease_id is not None or item.mission_event_id is not None)
            for item in self.outcomes
        ):
            raise ValueError("committed allocations require lease and mission event")
        if bool(selected) == (self.none_reason is not None):
            raise ValueError("explicit NONE reason required when no allocation")
        return self


class ResourceLease(FrozenContract):
    id: UUID
    tenant_id: UUID
    mission_id: UUID
    goal_id: UUID
    asset_id: UUID
    decision_id: UUID
    principal: Principal
    fence: Annotated[int, Field(strict=True, ge=1)]
    row_version: Positive
    state: LeaseState
    access: RepoAccess
    authority_epoch: Annotated[int, Field(strict=True, ge=1)]
    plan_version: Positive
    warrant_digest: Digest
    created_at: AwareDatetime
    expires_at: AwareDatetime
    hard_deadline: AwareDatetime
    claimed_at: AwareDatetime | None
    released_at: AwareDatetime | None


class LeaseClaim(FrozenContract):
    newly_claimed: bool
    lease: ResourceLease


class ScheduleResult(FrozenContract):
    decision: PortfolioDecision
    replayed: bool


class ReconciliationContext(FrozenContract):
    lease: ResourceLease
    mission_row_version: Positive
    checkpoint_digest: Digest | None

    @property
    def digest(self) -> str:
        from aeo_contracts.governance import contract_digest

        return contract_digest(self)


class ReconciliationProof(FrozenContract):
    """Only a trusted independent process/credential/effect observer can supply this."""

    context_digest: Digest
    observed_at: AwareDatetime
    expires_at: AwareDatetime
    evidence_digest: Digest
    worker_stopped: Annotated[bool, Field(strict=True)]
    sandbox_stopped: Annotated[bool, Field(strict=True)]
    credentials_revoked: Annotated[bool, Field(strict=True)]
    external_effects_reconciled: Annotated[bool, Field(strict=True)]


class AttentionItem(FrozenContract):
    id: UUID
    tenant_id: UUID
    mission_id: UUID
    owner_id: UUID
    reason: ScheduleReason
    decision_id: UUID
    first_seen_at: AwareDatetime
    last_seen_at: AwareDatetime
    review_by: AwareDatetime
    occurrences: Positive
    resolved_at: AwareDatetime | None
