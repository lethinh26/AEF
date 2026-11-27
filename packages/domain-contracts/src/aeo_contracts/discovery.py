"""Evidence-backed, read-only discovery contracts for deterministic CI analysis."""

from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator


class FindingAssessment(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    observation_ids: tuple[UUID, ...] = Field(min_length=2)
    hypothesis: str = Field(min_length=1)
    alternatives: tuple[str, ...] = Field(min_length=2)
    confidence_band: Literal["low", "medium", "high"]
    disconfirming_tests: tuple[str, ...] = Field(min_length=1)
    state: Literal["investigating"] = "investigating"

    @model_validator(mode="after")
    def distinct_evidence_and_hypotheses(self):
        if len(set(self.observation_ids)) != len(self.observation_ids):
            raise ValueError("Observation references must be distinct")
        hypotheses = [self.hypothesis, *self.alternatives]
        if any(not value.strip() for value in hypotheses) or len(
            {value.strip().casefold() for value in hypotheses}
        ) != len(hypotheses):
            raise ValueError("Competing hypotheses must be distinct and non-empty")
        return self


class OpportunityAssessment(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    goal_ids: tuple[UUID, ...] = ()  # Explicitly unaligned until reviewed by an owner.
    finding_ids: tuple[UUID, ...] = Field(min_length=1)
    asset_scope: tuple[UUID, ...] = Field(min_length=1)
    candidate_action: Literal["GATHER_EVIDENCE"] = "GATHER_EVIDENCE"
    expected_outcome: str
    negative_outcomes_to_watch: tuple[str, ...] = Field(min_length=1)
    why_now: str
    evidence_refs: tuple[UUID, ...] = Field(min_length=2)
    missing_evidence: tuple[str, ...] = Field(min_length=1)
    estimated_effect: Literal["unknown"] = "unknown"
    time_cost_band: Literal["unknown"] = "unknown"
    financial_cost_band: Literal["unknown"] = "unknown"
    reversibility: Literal["read_only"] = "read_only"
    risk_class: Literal["R0"] = "R0"
    proposed_autonomy: Literal["shadow_investigation"] = "shadow_investigation"
    assumptions: tuple[str, ...] = Field(min_length=1)
    review_by: AwareDatetime
    expiry: AwareDatetime
    dedup_key: str

    @model_validator(mode="after")
    def validate_review_window(self):
        if self.expiry < self.review_by:
            raise ValueError("Expiry must not precede review deadline")
        for refs in (self.goal_ids, self.finding_ids, self.asset_scope, self.evidence_refs):
            if len(set(refs)) != len(refs):
                raise ValueError("References must be distinct")
        return self


class DiscoveryDecision(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    source_id: UUID
    decided_at: AwareDatetime
    review_by: AwareDatetime
    selected_action: Literal["GATHER_EVIDENCE", "DO_NOTHING"]
    rationale: str
    input_observation_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    observation_count: int = Field(ge=0)
    changed_opportunity_ids: tuple[UUID, ...]
    excluded_actions: tuple[str, ...] = ("code_change", "deployment")

    @model_validator(mode="after")
    def validate_decision(self):
        if self.review_by <= self.decided_at:
            raise ValueError("Review deadline must follow decision time")
        return self
