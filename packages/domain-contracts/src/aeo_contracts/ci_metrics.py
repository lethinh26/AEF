"""Evidence-backed CI run population snapshots produced only by trusted ingestion."""

from datetime import datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

CI_SUCCESS_SOURCE = "github://actions/run-success-rate"
WINDOWS = {"1d": 1, "7d": 7, "14d": 14, "30d": 30}
MAX_POPULATION = 2000
Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
Count = Annotated[int, Field(strict=True, ge=0, le=MAX_POPULATION)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RunEvidence(Contract):
    observation_id: UUID
    payload_digest: Digest
    successful: bool = Field(strict=True)


class RunPopulation(Contract):
    window: Literal["1d", "7d", "14d", "30d"]
    evidence: tuple[RunEvidence, ...] = Field(max_length=MAX_POPULATION)

    @model_validator(mode="after")
    def distinct_observations(self):
        if len({r.observation_id for r in self.evidence}) != len(self.evidence):
            raise ValueError("Duplicate run evidence")
        return self

    @property
    def successful(self) -> int:
        return sum(r.successful for r in self.evidence)


class CISnapshot(Contract):
    collected_at: AwareDatetime
    covered_since: AwareDatetime | None
    populations: tuple[RunPopulation, ...] = Field(max_length=4)

    @model_validator(mode="after")
    def coverage(self):
        if len({p.window for p in self.populations}) != len(self.populations):
            raise ValueError("Duplicate window")
        for population in self.populations:
            if (
                self.covered_since
                and self.collected_at - timedelta(days=WINDOWS[population.window])
                < self.covered_since
            ):
                raise ValueError("Window not covered by poll")
        return self


class SourcePopulation(Contract):
    source_id: UUID
    asset_id: UUID
    collected_at: AwareDatetime
    successful: Count
    total: Count
    population_digest: Digest
    observation_ids: tuple[UUID, ...] = Field(max_length=MAX_POPULATION)

    @model_validator(mode="after")
    def validate_counts(self):
        if self.successful > self.total or self.total != len(set(self.observation_ids)):
            raise ValueError("Invalid population counts")
        if len(self.observation_ids) != self.total:
            raise ValueError("Duplicate evidence reference")
        return self


class CIMeasurementEvidence(Contract):
    method: Literal["github_completed_latest_attempt_v1"] = "github_completed_latest_attempt_v1"
    sources: tuple[SourcePopulation, ...] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def validate_sources(self):
        if len({s.asset_id for s in self.sources}) != len(self.sources):
            raise ValueError("Duplicate asset")
        if len({s.source_id for s in self.sources}) != len(self.sources):
            raise ValueError("Duplicate source")
        if sum(s.total for s in self.sources) > MAX_POPULATION:
            raise ValueError("Measurement population too large")
        return self

    @property
    def measured_at(self) -> datetime:
        return min(s.collected_at for s in self.sources)

    @property
    def sample_count(self) -> int:
        return sum(s.total for s in self.sources)

    @property
    def value(self) -> float:
        return (
            sum(s.successful for s in self.sources) / self.sample_count
            if self.sample_count
            else 0.0
        )
