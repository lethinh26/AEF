"""Integer resource accounting contracts for the durable budget ledger."""

from datetime import date, datetime
from enum import StrEnum
from typing import Annotated
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

# Integer micro-USD (1 USD = 1,000,000) and integer hard resource units.
# Bound each individual request/cap/actual well below PostgreSQL BIGINT.
MAX_BUDGET_UNIT = 10**15
Unit = Annotated[int, Field(strict=True, ge=0, le=MAX_BUDGET_UNIT)]
GoalVersion = Annotated[int, Field(strict=True, ge=1, le=2**31 - 1)]
Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
UNIT_FIELDS = ("cost_microusd", "requests", "steps", "seconds")


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class BudgetUnits(Contract):
    cost_microusd: Unit
    requests: Unit
    steps: Unit
    seconds: Unit


class BudgetScope(StrEnum):
    TENANT_MONTH = "tenant_month"
    GOAL_MONTH = "goal_month"
    MISSION = "mission"


class AccountSpec(Contract):
    tenant_id: UUID
    scope: BudgetScope
    scope_id: UUID
    goal_id: UUID | None
    goal_version: GoalVersion | None
    month_start: date | None
    limits: BudgetUnits

    @model_validator(mode="after")
    def validate_scope(self):
        if self.scope is BudgetScope.TENANT_MONTH:
            if (
                self.scope_id != self.tenant_id
                or self.goal_id is not None
                or self.goal_version is not None
            ):
                raise ValueError("invalid tenant scope")
        elif self.scope is BudgetScope.GOAL_MONTH:
            if self.goal_id is None or self.scope_id != self.goal_id:
                raise ValueError("invalid goal scope")
        elif self.goal_id is None:
            raise ValueError("mission scope requires a goal")
        if self.scope is not BudgetScope.TENANT_MONTH and self.goal_version is None:
            raise ValueError("goal and mission budgets require a charter version")
        if self.scope is BudgetScope.MISSION:
            if self.month_start is not None:
                raise ValueError("mission budget covers the mission lifetime")
        elif self.month_start is None or self.month_start.day != 1:
            raise ValueError("monthly budget requires the first day of a UTC month")
        return self


class ReservationRequest(Contract):
    tenant_id: UUID
    goal_id: UUID
    goal_version: GoalVersion
    mission_id: UUID
    operation_id: UUID
    action_digest: Digest
    amount: BudgetUnits
    lease_seconds: Annotated[int, Field(strict=True, ge=1, le=300)]

    @model_validator(mode="after")
    def require_hard_caps(self):
        if min(self.amount.requests, self.amount.steps, self.amount.seconds) == 0:
            raise ValueError("reserve positive request, step and elapsed-time limits")
        return self


class ReservationStatus(StrEnum):
    RESERVED = "reserved"
    STARTED = "started"
    RELEASED = "released"
    SETTLED = "settled"
    OVERRUN = "overrun"


class ReleaseReason(StrEnum):
    CANCELLED_BEFORE_START = "cancelled_before_start"
    LEASE_EXPIRED = "lease_expired"


class BudgetSettlement(Contract):
    actual: BudgetUnits
    # If not measured, charge at least the monetary reservation (or a higher
    # conservative estimate). Hard unit counts/time remain mandatory.
    cost_measured: Annotated[bool, Field(strict=True)]
    evidence_digest: Digest

    @model_validator(mode="after")
    def count_started_attempt(self):
        if min(self.actual.requests, self.actual.steps) == 0:
            raise ValueError("a started attempt consumes at least one request and step")
        return self


class ReservationView(Contract):
    id: UUID
    tenant_id: UUID
    goal_id: UUID
    goal_version: int
    mission_id: UUID
    operation_id: UUID
    action_digest: Digest
    month_start: date
    amount: BudgetUnits
    status: ReservationStatus
    created_at: AwareDatetime
    expires_at: AwareDatetime
    claim_id: UUID | None
    started_at: AwareDatetime | None
    finished_at: AwareDatetime | None
    release_reason: ReleaseReason | None
    settlement: BudgetSettlement | None


class ClaimResult(Contract):
    # False on replay: never treat a prior claim as permission to start again.
    newly_started: bool
    reservation: ReservationView


def utc_month_start(now: datetime) -> date:
    from datetime import UTC

    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("month attribution requires an aware datetime")
    return now.astimezone(UTC).date().replace(day=1)
