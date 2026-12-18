"""Independent observation records; CI telemetry is not a causal deployment result."""

from datetime import timedelta
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from aeo_contracts.ci_metrics import MAX_POPULATION, WINDOWS, RunPopulation
from aeo_contracts.governance import (
    Digest,
    FrozenContract,
    Principal,
    PrincipalType,
    contract_digest,
)


class PopulationProof(FrozenContract):
    source_id: UUID
    asset_id: UUID
    source_key: Annotated[str, Field(min_length=8, max_length=200, pattern=r"^github:")]
    collected_at: AwareDatetime
    covered_since: AwareDatetime
    population: RunPopulation
    population_digest: Digest

    @model_validator(mode="after")
    def covered(self):
        if self.covered_since > self.collected_at - timedelta(
            days=WINDOWS[self.population.window]
        ) or self.population_digest != contract_digest(self.population):
            raise ValueError("CI population coverage or digest invalid")
        return self

    @property
    def total(self) -> int:
        return len(self.population.evidence)

    @property
    def successful(self) -> int:
        return self.population.successful


class MetricTarget(FrozenContract):
    id: Annotated[str, Field(min_length=1, max_length=120)]
    target: Annotated[float, Field(ge=0, le=1)]
    min_samples: Annotated[int, Field(strict=True, ge=1)]


Window = Literal["1d", "7d", "14d", "30d"]


def _validate_sources(sources: tuple[PopulationProof, ...], window: Window) -> None:
    if (
        len({s.asset_id for s in sources}) != len(sources)
        or len({s.source_id for s in sources}) != len(sources)
        or len({s.source_key for s in sources}) != len(sources)
        or sum(s.total for s in sources) > MAX_POPULATION
        or any(s.population.window != window for s in sources)
    ):
        raise ValueError("duplicate, oversized or incompatible CI population")


class OutcomeBaseline(FrozenContract):
    tenant_id: UUID
    mission_id: UUID
    goal_id: UUID
    goal_version: Annotated[int, Field(strict=True, ge=1)]
    plan_version: Annotated[int, Field(strict=True, ge=1)]
    mission_spec_digest: Digest
    goal_spec_digest: Digest
    observer: Principal
    pinned_at: AwareDatetime
    window: Window
    stale_hours: Annotated[int, Field(strict=True, ge=1, le=8760)]
    review_grace_hours: Annotated[int, Field(strict=True, ge=1, le=24)]
    targets: tuple[MetricTarget, ...] = Field(min_length=1, max_length=100)
    sources: tuple[PopulationProof, ...] = Field(min_length=1, max_length=100)
    method: Literal["github_completed_latest_attempt_v1"] = "github_completed_latest_attempt_v1"

    @model_validator(mode="after")
    def valid_pin(self):
        _validate_sources(self.sources, self.window)
        if (
            self.observer.tenant_id != self.tenant_id
            or self.observer.type is not PrincipalType.SERVICE_WORKER
            or self.review_grace_hours != min(self.stale_hours, 24)
            or len({m.id for m in self.targets}) != len(self.targets)
            or any(
                not timedelta(0)
                <= self.pinned_at - s.collected_at
                < timedelta(hours=self.stale_hours)
                for s in self.sources
            )
        ):
            raise ValueError("invalid baseline identity, freshness or targets")
        return self


class DeliveryMilestone(FrozenContract):
    """Internal mission ledger event only, not a deployment or merge receipt."""

    event_id: UUID
    event_sequence: Annotated[int, Field(strict=True, ge=1)]
    recorded_at: AwareDatetime
    event_payload_digest: Digest
    gate_evidence_digest: Digest
    delivered_artifact_digest: Digest
    kind: Literal["mission_delivery_ledger_only"] = "mission_delivery_ledger_only"


class InconclusiveReason(StrEnum):
    NO_CAUSAL_CONTROLS = "no_causal_controls"
    DEPLOYMENT_RECEIPT_UNVERIFIED = "deployment_receipt_unverified"
    BASELINE_STALE_AT_DELIVERY = "baseline_stale_at_delivery"
    BASELINE_PROVENANCE_UNAVAILABLE = "baseline_provenance_unavailable"
    POST_EVIDENCE_UNAVAILABLE = "post_evidence_unavailable"
    POPULATION_CHANGED = "population_changed"
    INSUFFICIENT_SAMPLES = "insufficient_samples"
    GOAL_VERSION_CHANGED = "goal_version_changed"


class OutcomeReport(FrozenContract):
    tenant_id: UUID
    mission_id: UUID
    plan_version: Annotated[int, Field(strict=True, ge=1)]
    baseline_digest: Digest
    observer: Principal
    milestone: DeliveryMilestone
    window: Window
    due_at: AwareDatetime
    review_by: AwareDatetime
    recorded_at: AwareDatetime
    baseline_provenance_verified: bool = Field(strict=True)
    post_sources: tuple[PopulationProof, ...] | None = Field(
        default=None, min_length=1, max_length=100
    )
    reasons: tuple[InconclusiveReason, ...] = Field(min_length=2, max_length=8)
    status: Literal["OUTCOME_INCONCLUSIVE"] = "OUTCOME_INCONCLUSIVE"

    @model_validator(mode="after")
    def only_inconclusive(self):
        required = {
            InconclusiveReason.NO_CAUSAL_CONTROLS,
            InconclusiveReason.DEPLOYMENT_RECEIPT_UNVERIFIED,
        }
        if (
            self.observer.tenant_id != self.tenant_id
            or self.observer.type is not PrincipalType.SERVICE_WORKER
            or not required.issubset(self.reasons)
            or len(set(self.reasons)) != len(self.reasons)
            or self.due_at != self.milestone.recorded_at + timedelta(days=WINDOWS[self.window])
            or not timedelta(0) < self.review_by - self.due_at <= timedelta(hours=24)
            or self.recorded_at < self.due_at
            or (
                not self.baseline_provenance_verified
                and InconclusiveReason.BASELINE_PROVENANCE_UNAVAILABLE not in self.reasons
            )
        ):
            raise ValueError("invalid outcome report")
        if self.post_sources is not None:
            _validate_sources(self.post_sources, self.window)
            if not self.baseline_provenance_verified or any(
                not self.due_at <= s.collected_at <= min(self.review_by, self.recorded_at)
                for s in self.post_sources
            ):
                raise ValueError("post population is not independently bounded")
        elif not set(self.reasons).intersection(
            {
                InconclusiveReason.POST_EVIDENCE_UNAVAILABLE,
                InconclusiveReason.POPULATION_CHANGED,
                InconclusiveReason.BASELINE_PROVENANCE_UNAVAILABLE,
                InconclusiveReason.BASELINE_STALE_AT_DELIVERY,
                InconclusiveReason.GOAL_VERSION_CHANGED,
            }
        ):
            raise ValueError("missing post population requires a reason")
        return self


class ObservationStatus(StrEnum):
    WAITING_DELIVERY = "WAITING_DELIVERY"
    WAITING_WINDOW = "WAITING_WINDOW"
    WAITING_EVIDENCE = "WAITING_EVIDENCE"
    RECORDED = "RECORDED"


class ObservationProgress(FrozenContract):
    status: ObservationStatus
    due_at: AwareDatetime | None = None
    review_by: AwareDatetime | None = None
    report: OutcomeReport | None = None

    @model_validator(mode="after")
    def state_consistent(self):
        if (self.status is ObservationStatus.RECORDED) != (self.report is not None):
            raise ValueError("recorded outcome requires a report")
        if self.status is ObservationStatus.WAITING_DELIVERY:
            if self.due_at is not None or self.review_by is not None:
                raise ValueError("delivery milestone not yet observed")
        elif self.due_at is None or self.review_by is None:
            raise ValueError("observation window required")
        if self.report and (
            self.due_at != self.report.due_at or self.review_by != self.report.review_by
        ):
            raise ValueError("outcome window mismatch")
        return self
