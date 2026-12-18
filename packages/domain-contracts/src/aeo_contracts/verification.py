"""Immutable verification contracts. Authority comes from trusted service stores."""

from enum import StrEnum
from hashlib import sha256
from json import dumps
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, StringConstraints, model_validator

from aeo_contracts.governance import (
    Digest,
    FrozenContract,
    Principal,
    PrincipalType,
    RiskClass,
    Version,
    contract_digest,
)

MAX_ARTIFACT_BYTES = 4 * 1024 * 1024
MAX_ORACLE_BYTES = 256 * 1024
MAX_REPORT_BYTES = 512 * 1024
MAX_TESTS = 2000
CaseID = Annotated[
    str, StringConstraints(min_length=1, max_length=512, pattern=r"^[^\x00-\x1f\x7f]+$")
]
CommandRef = Annotated[str, StringConstraints(pattern=r"^test:[A-Za-z0-9][A-Za-z0-9_.-]{0,119}$")]
RunnerVersion = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.@/-]{0,79}$")]
Count = Annotated[int, Field(strict=True, ge=0, le=MAX_TESTS)]


def case_set_digest(case_ids: tuple[str, ...]) -> str:
    """Digest the exact, order-independent case inventory without exposing IDs."""
    canonical = dumps(sorted(case_ids), ensure_ascii=True, separators=(",", ":"))
    return "sha256:" + sha256(canonical.encode("ascii")).hexdigest()


class RunnerProfile(StrEnum):
    FIXTURE_JSON_V1 = "fixture_json_v1"
    SANDBOX_JUNIT_V1 = "sandbox_junit_v1"
    SANDBOX_STRUCTURED_V1 = "sandbox_structured_v1"


class TestStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    ERROR = "error"
    SKIPPED = "skipped"
    XFAILED = "xfailed"
    XPASSED = "xpassed"


class TestCaseResult(FrozenContract):
    case_id: CaseID
    status: TestStatus


class TestCounts(FrozenContract):
    total: Count
    passed: Count
    failed: Count
    errors: Count
    skipped: Count
    xfailed: Count = 0
    xpassed: Count = 0

    @model_validator(mode="after")
    def consistent(self):
        if (
            self.total
            != self.passed + self.failed + self.errors + self.skipped + self.xfailed + self.xpassed
        ):
            raise ValueError("Test counts do not reconcile")
        return self

    @property
    def all_passed(self) -> bool:
        return self.total > 0 and self.total == self.passed


class ParsedTestResult(FrozenContract):
    counts: TestCounts
    cases: tuple[TestCaseResult, ...] = Field(max_length=MAX_TESTS)

    @model_validator(mode="after")
    def reconcile(self):
        if len(set(case.case_id for case in self.cases)) != len(self.cases):
            raise ValueError("Duplicate case IDs")
        observed = {status: 0 for status in TestStatus}
        for case in self.cases:
            observed[case.status] += 1
        if self.counts != TestCounts(
            total=len(self.cases),
            passed=observed[TestStatus.PASSED],
            failed=observed[TestStatus.FAILED],
            errors=observed[TestStatus.ERROR],
            skipped=observed[TestStatus.SKIPPED],
            xfailed=observed[TestStatus.XFAILED],
            xpassed=observed[TestStatus.XPASSED],
        ):
            raise ValueError("Declared test counts differ from case results")
        return self


class OwnerAuthority(FrozenContract):
    """Resolved from the active asset ownership/identity store, never an agent."""

    tenant_id: UUID
    asset_id: UUID
    owner: Principal
    authority_epoch: Version
    active: bool = Field(strict=True)

    @model_validator(mode="after")
    def owner_scope(self):
        if self.owner.type != PrincipalType.HUMAN_USER or self.owner.tenant_id != self.tenant_id:
            raise ValueError("Asset owner must be a tenant human")
        return self


class TestRegistration(FrozenContract):
    tenant_id: UUID
    asset_id: UUID
    command_ref: CommandRef
    version: Version
    owner_id: UUID
    runner_id: UUID
    verifier_id: UUID
    profile: RunnerProfile
    runner_version: RunnerVersion
    oracle_digest: Digest
    required_case_ids: tuple[CaseID, ...] = Field(min_length=1, max_length=MAX_TESTS)
    max_risk: RiskClass
    authority_epoch: Version
    timeout_seconds: Annotated[int, Field(strict=True, ge=1, le=300)] = 120

    @model_validator(mode="after")
    def unique_cases(self):
        if len(set(self.required_case_ids)) != len(self.required_case_ids):
            raise ValueError("Required case IDs must be unique")
        if self.owner_id in (self.runner_id, self.verifier_id):
            raise ValueError("Runner and verifier must be service identities, not the owner")
        return self

    @property
    def digest(self) -> str:
        return contract_digest(self)


class TestApproval(FrozenContract):
    """Owner decision from the protected approval store; not cryptographic proof."""

    registration_digest: Digest
    approver: Principal
    approved_at: AwareDatetime


class RegistryPin(FrozenContract):
    command_ref: CommandRef
    version: Version
    registration_digest: Digest
    oracle_digest: Digest


class VerificationBinding(FrozenContract):
    """Trusted mission snapshot; both byte digests must be checked on actual data."""

    tenant_id: UUID
    asset_id: UUID
    mission_id: UUID
    goal_version: Version
    plan_version: Version
    policy_version: Version
    warrant_version: Version
    authority_epoch: Version
    executor: Principal
    risk: RiskClass
    input_digest: Digest
    artifact_digest: Digest

    @model_validator(mode="after")
    def scoped_executor(self):
        if self.executor.tenant_id != self.tenant_id:
            raise ValueError("Executor belongs to a different tenant")
        return self


class RunnerReceipt(FrozenContract):
    """Authenticated runner adapter output, never an agent-supplied report."""

    run_id: UUID
    binding: VerificationBinding
    pin: RegistryPin
    runner: Principal
    profile: RunnerProfile
    runner_version: RunnerVersion
    started_at: AwareDatetime
    finished_at: AwareDatetime
    report_digest: Digest
    exit_code: Annotated[int, Field(strict=True, ge=-255, le=255)]

    @model_validator(mode="after")
    def coherent_time(self):
        if self.finished_at < self.started_at:
            raise ValueError("Runner completion precedes start")
        return self


class TrustTier(StrEnum):
    L0 = "L0"
    L1 = "L1"
    L2 = "L2"
    L3 = "L3"


class VerificationResult(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    BLOCKED = "BLOCKED"


class VerificationReason(StrEnum):
    VERIFIED = "verified"
    REGISTRY_UNTRUSTED = "registry_untrusted"
    RISK_EXCEEDED = "risk_exceeded"
    IDENTITY_MISMATCH = "identity_mismatch"
    INPUT_MISMATCH = "input_mismatch"
    ARTIFACT_MISMATCH = "artifact_mismatch"
    ORACLE_MISMATCH = "oracle_mismatch"
    OVERSIZED = "oversized"
    RUNNER_UNAVAILABLE = "runner_unavailable"
    RUNNER_RECEIPT_MISMATCH = "runner_receipt_mismatch"
    REPORT_MISMATCH = "report_mismatch"
    INVALID_REPORT = "invalid_report"
    CASE_SET_MISMATCH = "case_set_mismatch"
    NO_TESTS = "no_tests"
    TEST_FAILURE = "test_failure"
    RUNNER_EXIT = "runner_exit"


class VerificationEvidence(FrozenContract):
    evidence_id: UUID
    kind: Literal["verification.test_run"] = "verification.test_run"
    binding: VerificationBinding
    pin: RegistryPin
    verifier: Principal
    verifier_version: Literal["independent-verifier@1"] = "independent-verifier@1"
    produced_at: AwareDatetime
    result: VerificationResult
    reason: VerificationReason
    trust_tier: TrustTier
    profile: RunnerProfile | None = None
    verified_input_digest: Digest | None = None
    verified_artifact_digest: Digest | None = None
    verified_oracle_digest: Digest | None = None
    verified_case_set_digest: Digest | None = None
    receipt: RunnerReceipt | None = None
    counts: TestCounts | None = None

    @model_validator(mode="after")
    def pass_invariants(self):
        if (
            self.verifier.tenant_id != self.binding.tenant_id
            or self.verifier.type != PrincipalType.SERVICE_WORKER
        ):
            raise ValueError("Verifier must be a tenant service identity")
        if self.verifier.id == self.binding.executor.id:
            raise ValueError("Executor cannot verify its own output")
        if self.result == VerificationResult.PASS:
            if (
                self.reason != VerificationReason.VERIFIED
                or self.trust_tier != TrustTier.L1
                or self.receipt is None
                or self.receipt.exit_code != 0
                or self.counts is None
                or not self.counts.all_passed
                or self.verified_input_digest != self.binding.input_digest
                or self.verified_artifact_digest != self.binding.artifact_digest
                or self.verified_oracle_digest != self.pin.oracle_digest
                or self.verified_case_set_digest is None
                or self.receipt.binding != self.binding
                or self.receipt.pin != self.pin
                or self.receipt.profile != self.profile
                or self.receipt.runner.type != PrincipalType.SERVICE_WORKER
                or self.receipt.runner.tenant_id != self.binding.tenant_id
                or self.receipt.runner.id == self.binding.executor.id
                or self.receipt.finished_at > self.produced_at
            ):
                raise ValueError("PASS requires independent, matching, positive-count evidence")
        elif self.trust_tier != TrustTier.L0 or self.reason == VerificationReason.VERIFIED:
            raise ValueError("Unsuccessful evidence cannot claim functional trust")
        return self


class EvidenceRecord(FrozenContract):
    """Digest detects modification, not a signature; custody remains essential."""

    evidence: VerificationEvidence
    digest: Digest

    @model_validator(mode="after")
    def verify_digest(self):
        if contract_digest(self.evidence) != self.digest:
            raise ValueError("Evidence digest mismatch")
        return self

    @classmethod
    def seal(cls, evidence: VerificationEvidence):
        return cls(evidence=evidence, digest=contract_digest(evidence))


class GateReason(StrEnum):
    SATISFIED = "satisfied"
    NO_REQUIRED_ORACLE = "no_required_oracle"
    REGISTRY_UNTRUSTED = "registry_untrusted"
    ARTIFACT_MISMATCH = "artifact_mismatch"
    INPUT_MISMATCH = "input_mismatch"
    INSUFFICIENT_TRUST = "insufficient_trust"
    MISSING_EVIDENCE = "missing_evidence"
    EVIDENCE_MISMATCH = "evidence_mismatch"
    HIGHER_RISK_REVIEW_REQUIRED = "higher_risk_review_required"
    DESTRUCTIVE_DENIED = "destructive_denied"


class VerificationGate(FrozenContract):
    satisfied: bool = Field(strict=True)
    reason: GateReason
    evidence_ids: tuple[UUID, ...] = ()
