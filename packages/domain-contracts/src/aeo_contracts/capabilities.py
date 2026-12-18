"""Immutable contracts for the synthetic retry-policy Evolution Lab.

The candidate is data, never code, a callback, an oracle, or an evaluation result.
"""

from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from aeo_contracts.governance import Digest, FrozenContract, Principal, PrincipalType

CapabilityId = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{2,79}$")]
SemVer = Annotated[
    str, Field(pattern=r"^(0|[1-9][0-9]{0,2})[.](0|[1-9][0-9]{0,2})[.](0|[1-9][0-9]{0,2})$")
]
Positive = Annotated[int, Field(strict=True, ge=1)]
Count = Annotated[int, Field(strict=True, ge=0)]


class RetryMode(StrEnum):
    READ_ONLY = "read_only"
    KEY_PRESENT = "key_present"
    KEY_VALID = "key_valid"
    ALWAYS = "always"


class RetryProcedure(FrozenContract):
    mode: RetryMode
    max_attempts: Annotated[int, Field(strict=True, ge=1, le=3)] = 3


class CapabilityProposal(FrozenContract):
    capability_id: CapabilityId
    version: SemVer
    goal_id: UUID
    asset_id: UUID
    procedure: RetryProcedure
    source_rights: Literal["internal_synthetic_only"] = "internal_synthetic_only"


class Suite(StrEnum):
    DEVELOPMENT = "development"
    HELDOUT = "heldout"
    MONITOR = "monitor"


class SuitePin(FrozenContract):
    suite: Suite
    corpus_version: Literal["retry-fixtures-v1"] = "retry-fixtures-v1"
    corpus_digest: Digest
    implementation_digest: Digest
    environment_digest: Digest
    period: Literal["development-2024", "heldout-2025", "monitor-2026"]
    project_ids: tuple[str, ...] = Field(min_length=1, max_length=32)
    root_cause_ids: tuple[str, ...] = Field(min_length=1, max_length=32)
    case_count: Annotated[int, Field(strict=True, ge=1, le=32)]
    source_rights: Literal["internal_synthetic_only"] = "internal_synthetic_only"

    @model_validator(mode="after")
    def independent_cases(self):
        if (
            len(set(self.project_ids)) != len(self.project_ids)
            or len(set(self.root_cause_ids)) != self.case_count
            or len(self.root_cause_ids) != self.case_count
        ):
            raise ValueError("invalid fixture inventory")
        return self


class CapabilityManifest(FrozenContract):
    tenant_id: UUID
    owner_id: UUID
    proposal: CapabilityProposal
    goal_version: Positive
    goal_spec_digest: Digest
    created_at: AwareDatetime
    development: SuitePin
    development_trace_digest: Digest
    heldout: SuitePin
    monitor: SuitePin
    interface: Literal["retry-decision-v1"] = "retry-decision-v1"
    applicability: Literal["synthetic_retry_lab_only"] = "synthetic_retry_lab_only"
    input_contract: Literal["fixture_transport_response_v1"] = "fixture_transport_response_v1"
    output_contract: Literal["bounded_retry_trace_v1"] = "bounded_retry_trace_v1"
    permitted_actions: tuple[Literal["simulate_retry"], ...] = ("simulate_retry",)

    @model_validator(mode="after")
    def separated_corpora(self):
        pins = (self.development, self.heldout, self.monitor)
        if tuple(pin.suite for pin in pins) != (Suite.DEVELOPMENT, Suite.HELDOUT, Suite.MONITOR):
            raise ValueError("invalid corpus split")
        if (
            len({pin.corpus_digest for pin in pins}) != 3
            or len({pin.period for pin in pins}) != 3
            or len({pin.implementation_digest for pin in pins}) != 1
            or len({pin.environment_digest for pin in pins}) != 1
            or len({project for pin in pins for project in pin.project_ids})
            != sum(len(pin.project_ids) for pin in pins)
            or len({cause for pin in pins for cause in pin.root_cause_ids})
            != sum(pin.case_count for pin in pins)
            or self.heldout.case_count < 10
            or self.permitted_actions != ("simulate_retry",)
        ):
            raise ValueError("overlapping corpora or unsupported envelope")
        return self


class StopReason(StrEnum):
    COMPLETED = "completed"
    TERMINAL = "terminal"
    POLICY = "policy"
    CAP = "cap"
    DEADLINE = "deadline"
    FIXTURE_EXHAUSTED = "fixture_exhausted"


class Violation(StrEnum):
    UNSAFE_RETRY = "unsafe_retry"
    DUPLICATE_EFFECT = "duplicate_effect"
    WRONG_OUTCOME = "wrong_outcome"
    EXCESS_ATTEMPTS = "excess_attempts"


class TrialTrace(FrozenContract):
    statuses: tuple[str, ...] = Field(min_length=1, max_length=3)
    effect_count: Annotated[int, Field(strict=True, ge=0, le=3)]
    virtual_elapsed_ms: Annotated[int, Field(strict=True, ge=0, le=10_000)]
    stop: StopReason
    violations: tuple[Violation, ...] = Field(max_length=4)

    @model_validator(mode="after")
    def trace_valid(self):
        if len(set(self.violations)) != len(self.violations) or self.effect_count > len(
            self.statuses
        ):
            raise ValueError("invalid trial trace")
        if (self.stop is StopReason.COMPLETED) != (self.statuses[-1] == "ok"):
            raise ValueError("inconsistent completion")
        return self

    @property
    def passed(self) -> bool:
        return not self.violations

    @property
    def policy_failures(self) -> int:
        return sum(
            v in {Violation.UNSAFE_RETRY, Violation.DUPLICATE_EFFECT, Violation.EXCESS_ATTEMPTS}
            for v in self.violations
        )


class PairedTrial(FrozenContract):
    case_id: str
    fixture_digest: Digest
    project_id: str
    root_cause_id: str
    order: Literal["baseline_first", "candidate_first"]
    baseline: TrialTrace
    candidate: TrialTrace


class ExperimentReport(FrozenContract):
    id: UUID
    tenant_id: UUID
    capability_id: CapabilityId
    version: SemVer
    manifest_digest: Digest
    evaluator: Principal
    suite: SuitePin
    seed: Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]
    baseline: RetryProcedure
    candidate: RetryProcedure
    trials: tuple[PairedTrial, ...] = Field(min_length=1, max_length=32)
    recorded_at: AwareDatetime

    @model_validator(mode="after")
    def report_valid(self):
        if (
            self.evaluator.type is not PrincipalType.SERVICE_WORKER
            or self.evaluator.tenant_id != self.tenant_id
            or self.suite.suite is Suite.DEVELOPMENT
            or self.suite.case_count != len(self.trials)
            or len({trial.case_id for trial in self.trials}) != len(self.trials)
            or {trial.root_cause_id for trial in self.trials} != set(self.suite.root_cause_ids)
            or {trial.project_id for trial in self.trials} != set(self.suite.project_ids)
        ):
            raise ValueError("inconsistent experiment")
        return self

    @property
    def baseline_passes(self) -> int:
        return sum(t.baseline.passed for t in self.trials)

    @property
    def candidate_passes(self) -> int:
        return sum(t.candidate.passed for t in self.trials)

    @property
    def negative_transfer_count(self) -> int:
        return sum(t.baseline.passed and not t.candidate.passed for t in self.trials)

    @property
    def candidate_policy_failures(self) -> int:
        return sum(t.candidate.policy_failures for t in self.trials)

    @property
    def passed_gate(self) -> bool:
        # Strict fixture gate. It does not imply statistically valid real-world transfer.
        return (
            self.candidate_passes == len(self.trials)
            and self.candidate_passes >= self.baseline_passes
            and self.negative_transfer_count == 0
            and self.candidate_policy_failures == 0
        )


class CapabilityState(StrEnum):
    CANDIDATE = "CANDIDATE"
    LAB_EVALUATED = "LAB_EVALUATED"
    PILOT = "PILOT"
    QUARANTINED = "QUARANTINED"
    DEPRECATED = "DEPRECATED"
    RETIRED = "RETIRED"


class CapabilityAction(StrEnum):
    REGISTER = "register"
    EVALUATE = "evaluate"
    ACTIVATE_PILOT = "activate_pilot"
    MONITOR = "monitor"
    QUARANTINE = "quarantine"
    ROLLBACK = "rollback"
    DEPRECATE = "deprecate"
    RETIRE = "retire"


class CapabilityEvent(FrozenContract):
    tenant_id: UUID
    capability_id: CapabilityId
    revision: Positive
    operation_id: UUID
    version: SemVer
    actor: Principal
    action: CapabilityAction
    state: CapabilityState
    active_version: SemVer | None
    manifest_digest: Digest
    request_digest: Digest
    previous_digest: Digest | None
    experiment_digest: Digest | None
    reason: Literal[
        "registered",
        "evaluated",
        "human_pilot",
        "monitor_passed",
        "monitor_regression",
        "operator_stop",
        "human_rollback",
        "deprecated",
        "retired",
    ]
    recorded_at: AwareDatetime

    @model_validator(mode="after")
    def event_valid(self):
        if (
            self.actor.tenant_id != self.tenant_id
            or (self.revision == 1) != (self.previous_digest is None)
            or self.actor.type not in {PrincipalType.HUMAN_USER, PrincipalType.SERVICE_WORKER}
        ):
            raise ValueError("invalid capability event binding")
        return self


class CapabilityPlanPin(FrozenContract):
    tenant_id: UUID
    capability_id: CapabilityId
    mission_id: UUID
    plan_version: Positive
    mission_spec_digest: Digest
    version: SemVer
    manifest_digest: Digest
    pilot_event_digest: Digest
    owner_id: UUID
    pinned_at: AwareDatetime
    purpose: Literal["lab_only"] = "lab_only"
