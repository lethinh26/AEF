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


class InvestigationDecision(BaseModel):
    """Severity measures observed repetition, not causal confidence or authority."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    signal_severity: Literal["medium", "high"]
    confidence_band: Literal["low"] = "low"
    disposition: Literal["INVESTIGATE"] = "INVESTIGATE"
    selected_action: Literal["GATHER_EVIDENCE"] = "GATHER_EVIDENCE"
    risk_class: Literal["R0"] = "R0"
    write_authorized: Literal[False] = False
    reason: Literal["repetition_is_not_causal_evidence"] = "repetition_is_not_causal_evidence"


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
    decision: InvestigationDecision | None = None  # Legacy assessments remain readable.
    signal_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def validate_review_window(self):
        if self.expiry < self.review_by:
            raise ValueError("Expiry must not precede review deadline")
        for refs in (self.goal_ids, self.finding_ids, self.asset_scope, self.evidence_refs):
            if len(set(refs)) != len(refs):
                raise ValueError("References must be distinct")
        return self


class DiscoveryDedupReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    scanned_observations: int = Field(ge=0)
    distinct_runs: int = Field(ge=0)
    superseded_or_replayed_observations: int = Field(ge=0)
    conflicting_runs: int = Field(ge=0)
    invalid_observations: int = Field(ge=0)
    current_failed_runs: int = Field(ge=0)
    candidate_clusters: int = Field(ge=0)

    @model_validator(mode="after")
    def counts_consistent(self):
        if (
            self.distinct_runs
            + self.superseded_or_replayed_observations
            + self.invalid_observations
            != self.scanned_observations
            or self.conflicting_runs + self.current_failed_runs > self.distinct_runs
            or self.candidate_clusters > self.current_failed_runs
        ):
            raise ValueError("Inconsistent discovery counts")
        return self


class ClusterDecision(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    fingerprint: str
    opportunity_id: UUID
    distinct_failed_runs: int = Field(ge=2)
    decision: InvestigationDecision
    disposition: Literal[
        "generated",
        "unchanged",
        "human_triage_retained",
        "below_activation_threshold",
        "cooldown_or_no_new_evidence",
        "assessment_expired",
    ]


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
    scan_status: Literal["evaluated", "incomplete", "bounded", "unavailable"] = "evaluated"
    dedup_report: DiscoveryDedupReport | None = None
    cluster_decisions: tuple[ClusterDecision, ...] = ()

    @model_validator(mode="after")
    def validate_decision(self):
        if self.review_by <= self.decided_at:
            raise ValueError("Review deadline must follow decision time")
        if self.scan_status != "evaluated" and (
            self.selected_action != "DO_NOTHING"
            or self.changed_opportunity_ids
            or self.cluster_decisions
        ):
            raise ValueError("Incomplete discovery cannot propose actions")
        if self.dedup_report is not None and (
            self.dedup_report.scanned_observations != self.observation_count
            or (
                self.scan_status == "evaluated"
                and self.dedup_report.candidate_clusters != len(self.cluster_decisions)
            )
        ):
            raise ValueError("Discovery audit population mismatch")
        if self.cluster_decisions and set(self.changed_opportunity_ids) != {
            entry.opportunity_id
            for entry in self.cluster_decisions
            if entry.disposition == "generated"
        }:
            raise ValueError("Discovery audit action mismatch")
        if not {"code_change", "deployment"} <= set(self.excluded_actions):
            raise ValueError("Discovery must exclude writes")
        return self
