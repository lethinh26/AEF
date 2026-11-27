"""Typed Goal OS charter and pure, fail-closed measurement/lifecycle decisions."""

from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AliasChoices,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    FiniteFloat,
    StringConstraints,
    model_validator,
)

from aeo_contracts.ci_metrics import CI_SUCCESS_SOURCE, WINDOWS, CIMeasurementEvidence

NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1024)]
MetricKey = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}$")]
Window = Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]{0,5}[smhdw]$")]
PositiveCount = Annotated[int, Field(strict=True, gt=0)]
NonnegativeCount = Annotated[int, Field(strict=True, ge=0)]
FiniteNumber = Annotated[FiniteFloat, Field(strict=True)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class GoalLifecycle(StrEnum):
    DRAFT = "draft"
    VALIDATING = "validating"
    ACTIVE = "active"
    DEGRADED = "degraded"
    SUSPENDED = "suspended"
    CLOSED = "closed"


class GoalMeasure(Contract):
    id: MetricKey
    sli: NonBlank
    target: FiniteNumber
    window: Window
    source: NonBlank
    min_sample_size: PositiveCount = Field(
        validation_alias=AliasChoices("min_sample_size", "minimum_samples")
    )

    @model_validator(mode="after")
    def supported_ci_definition(self):
        if self.source == CI_SUCCESS_SOURCE and (
            self.window not in WINDOWS or not 0 <= self.target <= 1
        ):
            raise ValueError("CI run success rate requires a supported window and ratio target")
        return self


class Guardrail(Contract):
    id: MetricKey
    expression: NonBlank


class GoalSpending(Contract):
    usd_per_month: Annotated[FiniteNumber, Field(ge=0)] = Field(
        validation_alias=AliasChoices("usd_per_month", "budget_usd_per_month")
    )
    usd_per_mission: Annotated[FiniteNumber, Field(ge=0)] = Field(
        validation_alias=AliasChoices("usd_per_mission", "per_mission_usd")
    )

    @model_validator(mode="after")
    def mission_within_month(self):
        if self.usd_per_mission > self.usd_per_month:
            raise ValueError("Per-mission budget cannot exceed monthly budget")
        return self


class GoalEscalation(Contract):
    stale_measurement_hours: Annotated[int, Field(strict=True, gt=0, le=8760)] = 24
    impact_threshold: Literal["low", "medium", "high", "critical"] = "high"


class GoalSpec(Contract):
    objective: NonBlank
    # The service resolves canonical refs/UUID strings against tenant asset ACLs,
    # then stores UUID strings to avoid silently retargeting renamed assets.
    asset_scope: tuple[NonBlank, ...] = Field(min_length=1, max_length=100)
    horizon: date
    measures: tuple[GoalMeasure, ...] = Field(min_length=1, max_length=100)
    guardrails: tuple[Guardrail | NonBlank, ...] = Field(min_length=1, max_length=100)
    autonomy_profile: Literal["read_only", "branch_only"]
    spending: GoalSpending
    escalation: GoalEscalation = Field(default_factory=GoalEscalation)
    stop_conditions: tuple[NonBlank, ...] = Field(min_length=1, max_length=100)
    review_interval_days: Annotated[int, Field(strict=True, gt=0, le=365)] = 30

    @model_validator(mode="after")
    def validate_charter(self):
        if len(set(self.asset_scope)) != len(self.asset_scope):
            raise ValueError("Asset scope cannot contain duplicates")
        keys = [measure.id for measure in self.measures]
        if len(set(keys)) != len(keys):
            raise ValueError("Measurement IDs must be unique")
        if self.autonomy_profile == "branch_only" and self.spending.usd_per_mission <= 0:
            raise ValueError("Branch-only goals require a positive mission budget")
        return self


class GoalMetadata(Contract):
    id: UUID
    tenant_id: UUID
    owner_user_id: UUID
    version: PositiveCount


class GoalStatus(Contract):
    lifecycle: GoalLifecycle = GoalLifecycle.DRAFT


class EngineeringGoal(Contract):
    api_version: Literal["aeo/v1alpha1"] = "aeo/v1alpha1"
    kind: Literal["EngineeringGoal"] = "EngineeringGoal"
    metadata: GoalMetadata
    spec: GoalSpec
    status: GoalStatus = Field(default_factory=GoalStatus)


class MeasurementSample(Contract):
    """A measurement from a trusted collector, pinned to an exact charter."""

    metric_id: MetricKey
    goal_version: PositiveCount
    measured_at: AwareDatetime
    source: NonBlank
    window: Window
    value: FiniteNumber
    sample_count: NonnegativeCount
    ci_evidence: CIMeasurementEvidence | None = None

    @model_validator(mode="after")
    def validate_ci_population(self):
        if self.source == CI_SUCCESS_SOURCE:
            evidence = self.ci_evidence
            if (
                evidence is None
                or self.window not in WINDOWS
                or self.value != evidence.value
                or self.sample_count != evidence.sample_count
                or max(s.collected_at for s in evidence.sources) > self.measured_at
            ):
                raise ValueError("CI measurement requires matching population evidence")
        elif self.ci_evidence is not None:
            raise ValueError("CI evidence cannot attest another source")
        return self


class MeasurementHealth(Contract):
    metric_id: str
    target: float
    window: str
    source: str
    minimum_samples: int
    measured_at: AwareDatetime | None = None
    sample_count: int | None = None
    value: float | None = None
    reason: Literal[
        "fresh",
        "missing",
        "stale",
        "insufficient_samples",
        "source_mismatch",
        "window_mismatch",
        "future_timestamp",
    ]


class GoalHealth(Contract):
    healthy: bool
    evaluated_at: AwareDatetime
    scope_authorized: bool = True
    # Only a necessary condition for write-side admission. Other policy,
    # budget, permission, revocation and permit checks remain mandatory.
    write_eligible: bool
    review_due: bool
    horizon_expired: bool
    measurements: tuple[MeasurementHealth, ...]


def evaluate_goal_health(
    spec: GoalSpec,
    samples: list[MeasurementSample],
    *,
    goal_version: int,
    lifecycle: GoalLifecycle,
    last_reviewed_at: datetime | None,
    now: datetime,
) -> GoalHealth:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Evaluation time must be timezone-aware")
    results = []
    for measure in spec.measures:
        # Do not fall back to an earlier successful measurement when the latest
        # one signals an outage, small sample count or incorrect source.
        sample = max(
            (
                sample
                for sample in samples
                if sample.metric_id == measure.id and sample.goal_version == goal_version
            ),
            key=lambda sample: sample.measured_at,
            default=None,
        )
        if sample is None:
            reason = "missing"
        elif sample.measured_at > now:
            reason = "future_timestamp"
        elif sample.source != measure.source:
            reason = "source_mismatch"
        elif sample.window != measure.window:
            reason = "window_mismatch"
        elif now - sample.measured_at >= timedelta(hours=spec.escalation.stale_measurement_hours):
            reason = "stale"
        elif sample.sample_count < measure.min_sample_size:
            reason = "insufficient_samples"
        else:
            reason = "fresh"
        results.append(
            MeasurementHealth(
                metric_id=measure.id,
                target=measure.target,
                window=measure.window,
                source=measure.source,
                minimum_samples=measure.min_sample_size,
                measured_at=sample.measured_at if sample else None,
                sample_count=sample.sample_count if sample else None,
                value=sample.value if sample and reason == "fresh" else None,
                reason=reason,
            )
        )
    review_due = (
        last_reviewed_at is None
        or last_reviewed_at > now
        or now - last_reviewed_at >= timedelta(days=spec.review_interval_days)
    )
    horizon_expired = spec.horizon < now.date()
    healthy = not (review_due or horizon_expired) and all(
        item.reason == "fresh" for item in results
    )
    return GoalHealth(
        healthy=healthy,
        evaluated_at=now,
        write_eligible=(
            healthy and lifecycle == GoalLifecycle.ACTIVE and spec.autonomy_profile == "branch_only"
        ),
        review_due=review_due,
        horizon_expired=horizon_expired,
        measurements=tuple(results),
    )


_TRANSITIONS = {
    "validate": {
        GoalLifecycle.DRAFT: GoalLifecycle.VALIDATING,
        GoalLifecycle.SUSPENDED: GoalLifecycle.VALIDATING,
    },
    "activate": {
        GoalLifecycle.VALIDATING: GoalLifecycle.ACTIVE,
        GoalLifecycle.DEGRADED: GoalLifecycle.ACTIVE,
    },
    "degrade": {GoalLifecycle.ACTIVE: GoalLifecycle.DEGRADED},
    "suspend": {
        GoalLifecycle.VALIDATING: GoalLifecycle.SUSPENDED,
        GoalLifecycle.ACTIVE: GoalLifecycle.SUSPENDED,
        GoalLifecycle.DEGRADED: GoalLifecycle.SUSPENDED,
    },
    "close": {
        state: GoalLifecycle.CLOSED for state in GoalLifecycle if state != GoalLifecycle.CLOSED
    },
    "reopen": {GoalLifecycle.CLOSED: GoalLifecycle.DRAFT},
}


def next_lifecycle(current: GoalLifecycle, action: str, *, healthy: bool = False) -> GoalLifecycle:
    target = _TRANSITIONS.get(action, {}).get(current)
    if target is None:
        raise ValueError(f"Cannot {action} a {current.value} goal")
    if action == "activate" and not healthy:
        raise ValueError("Activation requires fresh measurements and a current charter review")
    return target
