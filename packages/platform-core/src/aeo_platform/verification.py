"""Protected registry, independent verifier, and advisory verification gate.

All constructors taking authority, mission bindings, runner adapters or evidence
are trusted service composition boundaries; never expose them as agent APIs.
"""

from collections.abc import Awaitable, Callable, Generator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Protocol
from uuid import UUID, uuid4

from aeo_contracts.governance import Principal, PrincipalType, RiskClass, contract_digest
from aeo_contracts.verification import (
    MAX_ARTIFACT_BYTES,
    MAX_ORACLE_BYTES,
    MAX_REPORT_BYTES,
    EvidenceRecord,
    GateReason,
    OwnerAuthority,
    RegistryPin,
    RunnerProfile,
    RunnerReceipt,
    TestApproval,
    TestCounts,
    TestRegistration,
    TrustTier,
    VerificationBinding,
    VerificationEvidence,
    VerificationGate,
    VerificationReason,
    VerificationResult,
    case_set_digest,
)
from pydantic import ValidationError

from aeo_platform.test_reports import InvalidTestReport, parse_junit_report, parse_structured_report


class VerificationDenied(ValueError):
    """Invalid verifier authority; caller must not proceed."""


def sha256_bytes(data: bytes) -> str:
    if not isinstance(data, bytes):
        raise TypeError("Verification requires immutable bytes")
    return "sha256:" + sha256(data).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class RegisteredTest:
    registration: TestRegistration
    approval: TestApproval
    oracle: bytes

    @property
    def pin(self) -> RegistryPin:
        return RegistryPin(
            command_ref=self.registration.command_ref,
            version=self.registration.version,
            registration_digest=self.registration.digest,
            oracle_digest=self.registration.oracle_digest,
        )


def approve_test(
    registration: TestRegistration,
    oracle: bytes,
    *,
    authority: OwnerAuthority,
    authenticated_owner: Principal,
    now: datetime,
) -> RegisteredTest:
    """Trusted management path: requires the current authenticated asset owner."""
    try:
        registration = TestRegistration.model_validate(registration.model_dump(mode="python"))
        authority = OwnerAuthority.model_validate(authority.model_dump(mode="python"))
        authenticated_owner = Principal.model_validate(
            authenticated_owner.model_dump(mode="python")
        )
    except (AttributeError, ValidationError) as error:
        raise VerificationDenied("Invalid owner authority or registration") from error
    if (
        not authority.active
        or authority.owner != authenticated_owner
        or authenticated_owner.type != PrincipalType.HUMAN_USER
        or registration.tenant_id != authority.tenant_id
        or registration.asset_id != authority.asset_id
        or registration.owner_id != authenticated_owner.id
        or registration.authority_epoch != authority.authority_epoch
    ):
        raise VerificationDenied("Only the active asset owner may approve its test registration")
    if (
        not isinstance(oracle, bytes)
        or not oracle
        or len(oracle) > MAX_ORACLE_BYTES
        or sha256_bytes(oracle) != registration.oracle_digest
    ):
        raise VerificationDenied("Owner oracle does not match its pinned digest")
    return RegisteredTest(
        registration=registration,
        approval=TestApproval(
            registration_digest=registration.digest,
            approver=authenticated_owner,
            approved_at=now,
        ),
        oracle=oracle,
    )


@dataclass(frozen=True, slots=True)
class ProtectedTestRegistry:
    """Immutable snapshot of current owner-approved registrations and oracle bytes.

    A production adapter must load this snapshot from owner-controlled storage
    inaccessible to executor writes; the in-process tuple is not an ACL store.
    """

    authorities: tuple[OwnerAuthority, ...]
    entries: tuple[RegisteredTest, ...]

    def __post_init__(self):
        if type(self.authorities) is not tuple or type(self.entries) is not tuple:
            raise VerificationDenied("Registry requires immutable snapshots")
        try:
            validated_authorities = tuple(
                OwnerAuthority.model_validate(row.model_dump(mode="python"))
                for row in self.authorities
            )
            validated_entries = tuple(
                RegisteredTest(
                    registration=TestRegistration.model_validate(
                        entry.registration.model_dump(mode="python")
                    ),
                    approval=TestApproval.model_validate(entry.approval.model_dump(mode="python")),
                    oracle=entry.oracle,
                )
                for entry in self.entries
            )
        except (AttributeError, ValidationError) as error:
            raise VerificationDenied("Invalid protected registry snapshot") from error
        object.__setattr__(self, "authorities", validated_authorities)
        object.__setattr__(self, "entries", validated_entries)
        authorities = {(row.tenant_id, row.asset_id): row for row in self.authorities}
        if len(authorities) != len(self.authorities):
            raise VerificationDenied("Duplicate asset ownership records")
        keys = set()
        for entry in self.entries:
            registration = entry.registration
            key = (registration.tenant_id, registration.asset_id, registration.command_ref)
            if key in keys:
                raise VerificationDenied("Duplicate current test registration")
            keys.add(key)
            authority = authorities.get((registration.tenant_id, registration.asset_id))
            if (
                authority is None
                or not authority.active
                or authority.owner.id != registration.owner_id
                or authority.owner != entry.approval.approver
                or authority.authority_epoch != registration.authority_epoch
                or entry.approval.registration_digest != registration.digest
                or not isinstance(entry.oracle, bytes)
                or not entry.oracle
                or len(entry.oracle) > MAX_ORACLE_BYTES
                or sha256_bytes(entry.oracle) != registration.oracle_digest
            ):
                raise VerificationDenied("Registry contains an untrusted owner approval or oracle")

    def resolve(self, binding: VerificationBinding, pin: RegistryPin) -> RegisteredTest:
        for entry in self.entries:
            registration = entry.registration
            if (
                registration.tenant_id == binding.tenant_id
                and registration.asset_id == binding.asset_id
                and entry.pin == pin
            ):
                return entry
        raise VerificationDenied("Mission test pin is not in the current protected registry")


@dataclass(frozen=True, slots=True)
class RunRequest:
    run_id: UUID
    binding: VerificationBinding
    pin: RegistryPin
    registration: TestRegistration
    input_bytes: bytes
    artifact: bytes
    oracle: bytes
    issued_at: datetime
    deadline: datetime


@dataclass(frozen=True, slots=True)
class RunnerOutput:
    receipt: RunnerReceipt
    report: bytes


@dataclass(frozen=True, slots=True, repr=False)
class VerificationObservation:
    record: EvidenceRecord
    report: bytes | None


class TrustedRunner(Protocol):
    """Implementation installed by trusted operator; never a model callback."""

    @property
    def identity(self) -> Principal: ...

    @property
    def profile(self) -> RunnerProfile: ...

    def run(self, request: RunRequest) -> RunnerOutput: ...


@dataclass(frozen=True, slots=True)
class IndependentVerifier:
    registry: ProtectedTestRegistry
    identity: Principal
    runners: tuple[TrustedRunner, ...]
    clock: Callable[[], datetime] = _now

    def verify(
        self,
        binding: VerificationBinding,
        pin: RegistryPin,
        *,
        input_bytes: bytes,
        artifact: bytes,
    ) -> EvidenceRecord:
        attempt = self._attempt(binding, pin, input_bytes=input_bytes, artifact=artifact)
        try:
            runner, request = next(attempt)
            try:
                output = runner.run(request)
            except Exception:
                output = None
            attempt.send(output)
        except StopIteration as completed:
            return completed.value
        finally:
            attempt.close()
        raise VerificationDenied("Unexpected verification protocol")

    async def observe_async(
        self,
        binding: VerificationBinding,
        pin: RegistryPin,
        *,
        input_bytes: bytes,
        artifact: bytes,
        current: Callable[[], Awaitable[bool]],
    ) -> VerificationObservation:
        """Use an installed async runner and live fence, without thread detachment.

        No synchronous fallback is allowed. Cancellation propagates to the
        runner, which owns physical cleanup; callers retain unknown holds.
        """
        attempt = self._attempt(binding, pin, input_bytes=input_bytes, artifact=artifact)
        output = None
        try:
            runner, request = next(attempt)
            try:
                if await current():
                    output = await runner.run_async(request, current=current)
                    if not await current():
                        output = None
            except Exception:
                output = None
            attempt.send(output)
        except StopIteration as completed:
            record = completed.value
            report = (
                output.report
                if output is not None
                and record.evidence.receipt is not None
                and isinstance(output.report, bytes)
                and sha256_bytes(output.report) == record.evidence.receipt.report_digest
                else None
            )
            return VerificationObservation(record, report)
        finally:
            attempt.close()
        raise VerificationDenied("Unexpected verification protocol")

    def _attempt(
        self,
        binding: VerificationBinding,
        pin: RegistryPin,
        *,
        input_bytes: bytes,
        artifact: bytes,
    ) -> Generator[tuple[TrustedRunner, RunRequest], RunnerOutput | None, EvidenceRecord]:
        # Principal and binding come from authenticated services. A mismatched
        # verifier cannot mint even a rejected evidence record for that mission.
        if (
            self.identity.type != PrincipalType.SERVICE_WORKER
            or self.identity.tenant_id != binding.tenant_id
            or self.identity.id == binding.executor.id
        ):
            raise VerificationDenied("Independent tenant verifier identity required")
        receipt: RunnerReceipt | None = None
        counts: TestCounts | None = None
        profile: RunnerProfile | None = None
        input_digest = artifact_digest = oracle_digest = None
        case_digest = None

        def result(reason: VerificationReason, status: VerificationResult) -> EvidenceRecord:
            return EvidenceRecord.seal(
                VerificationEvidence(
                    evidence_id=uuid4(),
                    binding=binding,
                    pin=pin,
                    verifier=self.identity,
                    produced_at=self.clock(),
                    result=status,
                    reason=reason,
                    trust_tier=TrustTier.L1 if status == VerificationResult.PASS else TrustTier.L0,
                    profile=profile,
                    verified_input_digest=input_digest,
                    verified_artifact_digest=artifact_digest,
                    verified_oracle_digest=oracle_digest,
                    verified_case_set_digest=case_digest,
                    receipt=receipt,
                    counts=counts,
                )
            )

        def blocked(reason: VerificationReason) -> EvidenceRecord:
            return result(reason, VerificationResult.BLOCKED)

        try:
            entry = self.registry.resolve(binding, pin)
        except VerificationDenied:
            return blocked(VerificationReason.REGISTRY_UNTRUSTED)
        registration = entry.registration
        profile = registration.profile
        if self.identity.id != registration.verifier_id or binding.executor.id in (
            registration.runner_id,
            registration.owner_id,
        ):
            return blocked(VerificationReason.IDENTITY_MISMATCH)
        if binding.risk.rank > registration.max_risk.rank or binding.risk == RiskClass.R4:
            return blocked(VerificationReason.RISK_EXCEEDED)
        if (
            not isinstance(input_bytes, bytes)
            or not isinstance(artifact, bytes)
            or len(input_bytes) > MAX_ARTIFACT_BYTES
            or len(artifact) > MAX_ARTIFACT_BYTES
            or len(entry.oracle) > MAX_ORACLE_BYTES
        ):
            return blocked(VerificationReason.OVERSIZED)
        input_digest = sha256_bytes(input_bytes)
        artifact_digest = sha256_bytes(artifact)
        oracle_digest = sha256_bytes(entry.oracle)
        if input_digest != binding.input_digest:
            return blocked(VerificationReason.INPUT_MISMATCH)
        if artifact_digest != binding.artifact_digest:
            return blocked(VerificationReason.ARTIFACT_MISMATCH)
        if oracle_digest != pin.oracle_digest:
            return blocked(VerificationReason.ORACLE_MISMATCH)
        matching = [
            runner
            for runner in self.runners
            if runner.identity.id == registration.runner_id
            and runner.profile == registration.profile
        ]
        if len(matching) != 1:
            return blocked(VerificationReason.RUNNER_UNAVAILABLE)
        runner = matching[0]
        if (
            runner.identity.type != PrincipalType.SERVICE_WORKER
            or runner.identity.tenant_id != binding.tenant_id
        ):
            return blocked(VerificationReason.IDENTITY_MISMATCH)
        issued_at = self.clock()
        if entry.approval.approved_at > issued_at:
            return blocked(VerificationReason.REGISTRY_UNTRUSTED)
        request = RunRequest(
            run_id=uuid4(),
            binding=binding,
            pin=pin,
            registration=registration,
            input_bytes=input_bytes,
            artifact=artifact,
            oracle=entry.oracle,
            issued_at=issued_at,
            deadline=issued_at + timedelta(seconds=registration.timeout_seconds),
        )
        try:
            output = yield runner, request
            if output is None:
                return blocked(VerificationReason.RUNNER_UNAVAILABLE)
            # Revalidate even if a trusted adapter accidentally used model_copy.
            observed = RunnerReceipt.model_validate(output.receipt.model_dump(mode="python"))
        except Exception:
            # Raw adapter failure text can contain secrets or untrusted reports.
            return blocked(VerificationReason.RUNNER_UNAVAILABLE)
        if (
            observed.run_id != request.run_id
            or observed.binding != binding
            or observed.pin != pin
            or observed.runner != runner.identity
            or observed.profile != registration.profile
            or observed.runner_version != registration.runner_version
            or observed.started_at < request.issued_at
            or observed.finished_at > self.clock()
            or observed.finished_at > request.deadline
            or self.clock() > request.deadline
        ):
            return blocked(VerificationReason.RUNNER_RECEIPT_MISMATCH)
        receipt = observed
        if not isinstance(output.report, bytes) or len(output.report) > MAX_REPORT_BYTES:
            return blocked(VerificationReason.OVERSIZED)
        if sha256_bytes(output.report) != observed.report_digest:
            return blocked(VerificationReason.REPORT_MISMATCH)
        try:
            parser = (
                parse_junit_report
                if profile == RunnerProfile.SANDBOX_JUNIT_V1
                else parse_structured_report
            )
            parsed = parser(output.report)
        except InvalidTestReport:
            return blocked(VerificationReason.INVALID_REPORT)
        counts = parsed.counts
        case_digest = case_set_digest(tuple(case.case_id for case in parsed.cases))
        if counts.total == 0:
            return result(VerificationReason.NO_TESTS, VerificationResult.FAIL)
        if set(case.case_id for case in parsed.cases) != set(registration.required_case_ids):
            return result(VerificationReason.CASE_SET_MISMATCH, VerificationResult.FAIL)
        if not counts.all_passed:
            return result(VerificationReason.TEST_FAILURE, VerificationResult.FAIL)
        if receipt.exit_code != 0:
            return result(VerificationReason.RUNNER_EXIT, VerificationResult.FAIL)
        return result(VerificationReason.VERIFIED, VerificationResult.PASS)


def evaluate_verification_gate(
    registry: ProtectedTestRegistry,
    binding: VerificationBinding,
    required: tuple[RegistryPin, ...],
    records: tuple[EvidenceRecord, ...],
    *,
    input_bytes: bytes,
    artifact: bytes,
    now: datetime | None = None,
) -> VerificationGate:
    """Advisory VERIFYING-stage gate, never a delivery permit.

    The trusted mission/evidence adapter must supply the current complete
    required suite pins and latest terminal evidence for each suite. There is
    no fallback to previous successful runs, and no model-supplied evidence.
    """

    def deny(reason: GateReason) -> VerificationGate:
        return VerificationGate(satisfied=False, reason=reason)

    now = now or _now()
    if now.tzinfo is None or now.utcoffset() is None:
        return deny(GateReason.EVIDENCE_MISMATCH)
    if binding.risk == RiskClass.R4:
        return deny(GateReason.DESTRUCTIVE_DENIED)
    if binding.risk.rank >= RiskClass.R2.rank:
        return deny(GateReason.HIGHER_RISK_REVIEW_REQUIRED)
    if not required:
        return deny(GateReason.NO_REQUIRED_ORACLE)
    if len({pin.command_ref for pin in required}) != len(required):
        return deny(GateReason.REGISTRY_UNTRUSTED)
    if (
        not isinstance(input_bytes, bytes)
        or len(input_bytes) > MAX_ARTIFACT_BYTES
        or sha256_bytes(input_bytes) != binding.input_digest
    ):
        return deny(GateReason.INPUT_MISMATCH)
    if (
        not isinstance(artifact, bytes)
        or len(artifact) > MAX_ARTIFACT_BYTES
        or sha256_bytes(artifact) != binding.artifact_digest
    ):
        return deny(GateReason.ARTIFACT_MISMATCH)
    if len(records) != len(required):
        return deny(GateReason.MISSING_EVIDENCE)
    evidence_ids = []
    run_ids: set[UUID] = set()
    for pin in required:
        try:
            entry = registry.resolve(binding, pin)
            registration = entry.registration
        except VerificationDenied:
            return deny(GateReason.REGISTRY_UNTRUSTED)
        if binding.risk.rank > registration.max_risk.rank:
            return deny(GateReason.INSUFFICIENT_TRUST)
        matches = [record for record in records if record.evidence.pin == pin]
        if len(matches) != 1:
            return deny(GateReason.MISSING_EVIDENCE)
        record = matches[0]
        try:
            # Protect against invalid constructed/copy-updated Pydantic objects.
            record = EvidenceRecord.model_validate(record.model_dump(mode="python"))
        except (ValidationError, ValueError):
            return deny(GateReason.EVIDENCE_MISMATCH)
        evidence = record.evidence
        if contract_digest(evidence) != record.digest or evidence.binding != binding:
            return deny(GateReason.EVIDENCE_MISMATCH)
        if (
            evidence.result != VerificationResult.PASS
            or evidence.trust_tier != TrustTier.L1
            or evidence.profile != registration.profile
            or evidence.profile == RunnerProfile.FIXTURE_JSON_V1
            or evidence.receipt is None
            or evidence.counts is None
        ):
            return deny(GateReason.INSUFFICIENT_TRUST)
        if (
            evidence.verifier.id != registration.verifier_id
            or evidence.receipt.runner.id != registration.runner_id
            or evidence.receipt.runner_version != registration.runner_version
            or binding.executor.id
            in (registration.owner_id, registration.runner_id, registration.verifier_id)
            or evidence.counts.total != len(registration.required_case_ids)
            or evidence.verified_case_set_digest != case_set_digest(registration.required_case_ids)
            or evidence.receipt.started_at < entry.approval.approved_at
            or evidence.produced_at > now
            or evidence.receipt.finished_at - evidence.receipt.started_at
            > timedelta(seconds=registration.timeout_seconds)
            or evidence.evidence_id in evidence_ids
            or evidence.receipt.run_id in run_ids
        ):
            return deny(GateReason.EVIDENCE_MISMATCH)
        evidence_ids.append(evidence.evidence_id)
        run_ids.add(evidence.receipt.run_id)
    return VerificationGate(
        satisfied=True, reason=GateReason.SATISFIED, evidence_ids=tuple(evidence_ids)
    )
