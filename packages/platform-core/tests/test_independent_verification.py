from dataclasses import FrozenInstanceError, dataclass, replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from aeo_contracts.governance import Principal, PrincipalType, RiskClass
from aeo_contracts.verification import (
    MAX_ARTIFACT_BYTES,
    MAX_REPORT_BYTES,
    EvidenceRecord,
    GateReason,
    OwnerAuthority,
    RunnerProfile,
    RunnerReceipt,
    TrustTier,
    VerificationBinding,
    VerificationReason,
    VerificationResult,
)
from aeo_contracts.verification import (
    TestRegistration as Registration,
)
from aeo_platform.fixture_verifier import JsonFixtureRunner
from aeo_platform.verification import (
    IndependentVerifier,
    ProtectedTestRegistry,
    RunnerOutput,
    RunRequest,
    VerificationDenied,
    approve_test,
    evaluate_verification_gate,
    sha256_bytes,
)
from pydantic import ValidationError

BASELINE = b'{"checkout":{"duplicate":true}}'
CANDIDATE = b'{"checkout":{"duplicate":false}}'
ORACLE = b'{"cases":[{"case_id":"no_duplicate","path":["checkout","duplicate"],"operator":"equals","expected":false},{"case_id":"no_error","path":["error"],"operator":"absent"}]}'


@dataclass(frozen=True)
class Setup:
    authority: OwnerAuthority
    registration: Registration
    registry: ProtectedTestRegistry
    binding: VerificationBinding
    verifier: Principal
    runner: Principal

    @property
    def pin(self):
        return self.registry.entries[0].pin


def setup(
    profile=RunnerProfile.FIXTURE_JSON_V1,
    *,
    case_ids=("no_duplicate", "no_error"),
    artifact=CANDIDATE,
    risk=RiskClass.R1,
    max_risk=RiskClass.R1,
):
    tenant, asset = uuid4(), uuid4()
    owner = Principal(id=uuid4(), type=PrincipalType.HUMAN_USER, tenant_id=tenant)
    verifier = Principal(id=uuid4(), type=PrincipalType.SERVICE_WORKER, tenant_id=tenant)
    runner = Principal(id=uuid4(), type=PrincipalType.SERVICE_WORKER, tenant_id=tenant)
    executor = Principal(id=uuid4(), type=PrincipalType.AGENT_RUN, tenant_id=tenant)
    authority = OwnerAuthority(
        tenant_id=tenant, asset_id=asset, owner=owner, authority_epoch=1, active=True
    )
    registration = Registration(
        tenant_id=tenant,
        asset_id=asset,
        command_ref="test:checkout",
        version=1,
        owner_id=owner.id,
        runner_id=runner.id,
        verifier_id=verifier.id,
        profile=profile,
        runner_version="json-fixture@1"
        if profile == RunnerProfile.FIXTURE_JSON_V1
        else "mock-sandbox@1",
        oracle_digest=sha256_bytes(ORACLE),
        required_case_ids=case_ids,
        max_risk=max_risk,
        authority_epoch=1,
    )
    entry = approve_test(
        registration, ORACLE, authority=authority, authenticated_owner=owner, now=datetime.now(UTC)
    )
    registry = ProtectedTestRegistry((authority,), (entry,))
    binding = VerificationBinding(
        tenant_id=tenant,
        asset_id=asset,
        mission_id=uuid4(),
        goal_version=1,
        plan_version=1,
        policy_version=1,
        warrant_version=1,
        authority_epoch=1,
        executor=executor,
        risk=risk,
        input_digest=sha256_bytes(BASELINE),
        artifact_digest=sha256_bytes(artifact),
    )
    return Setup(authority, registration, registry, binding, verifier, runner)


def verify(state, runner=None, *, input_bytes=BASELINE, artifact=CANDIDATE, pin=None, binding=None):
    verifier = IndependentVerifier(
        state.registry, state.verifier, (runner or JsonFixtureRunner(state.runner),)
    )
    return verifier.verify(
        binding or state.binding, pin or state.pin, input_bytes=input_bytes, artifact=artifact
    )


def gate(state, records, *, required=None, input_bytes=BASELINE, artifact=CANDIDATE, binding=None):
    return evaluate_verification_gate(
        state.registry,
        binding or state.binding,
        (state.pin,) if required is None else required,
        tuple(records),
        input_bytes=input_bytes,
        artifact=artifact,
    )


def test_actual_fixture_runner_executes_protected_assertions_and_cannot_promote_mission():
    state = setup()
    evidence = verify(state)
    assert evidence.evidence.result == VerificationResult.PASS
    assert evidence.evidence.trust_tier == TrustTier.L1
    assert evidence.evidence.counts.total == evidence.evidence.counts.passed == 2
    assert evidence.evidence.verified_artifact_digest == sha256_bytes(CANDIDATE)
    assert evidence.evidence.receipt.runner == state.runner
    assert evidence.evidence.verifier == state.verifier
    assert evidence.evidence.verified_oracle_digest == sha256_bytes(ORACLE)
    assert evidence.evidence.verified_input_digest == sha256_bytes(BASELINE)
    assert gate(state, [evidence]).reason == GateReason.INSUFFICIENT_TRUST
    with pytest.raises(ValidationError):
        evidence.evidence.result = VerificationResult.FAIL
    with pytest.raises(FrozenInstanceError):
        state.registry.entries = ()


@pytest.mark.parametrize(
    "candidate,failed,errors",
    [
        (BASELINE, 1, 0),
        (b'{"checkout":{"duplicate":0}}', 1, 0),
        (b'{"checkout":{"duplicate":false},"error":"bad"}', 1, 0),
        (b'{"checkout":{"duplicate":false},"error":null}', 1, 0),
        (b'{"checkout":{"duplicate":false},"checkout":{"duplicate":true}}', 0, 2),
        (b'["not an object"]', 0, 2),
        (b"not JSON", 0, 2),
    ],
)
def test_actual_fixture_runner_does_not_turn_bad_artifacts_into_pass(candidate, failed, errors):
    state = setup(artifact=candidate)
    evidence = verify(state, artifact=candidate).evidence
    assert evidence.result == VerificationResult.FAIL
    assert evidence.reason == VerificationReason.TEST_FAILURE
    assert evidence.trust_tier == TrustTier.L0
    assert evidence.counts.failed == failed
    assert evidence.counts.errors == errors


def test_input_and_artifact_swap_and_size_rejected_before_runner():
    state = setup()
    assert (
        verify(state, input_bytes=b"changed").evidence.reason == VerificationReason.INPUT_MISMATCH
    )
    assert (
        verify(state, artifact=b"changed").evidence.reason == VerificationReason.ARTIFACT_MISMATCH
    )
    assert (
        verify(state, artifact=b"a" * (MAX_ARTIFACT_BYTES + 1)).evidence.reason
        == VerificationReason.OVERSIZED
    )


def test_registry_rejects_wrong_owner_changed_oracle_and_stale_authority():
    state = setup()
    for authority, actor, oracle in (
        (state.authority, state.runner, ORACLE),
        (state.authority, state.authority.owner.model_copy(update={"id": uuid4()}), ORACLE),
        (state.authority.model_copy(update={"active": False}), state.authority.owner, ORACLE),
        (state.authority.model_copy(update={"authority_epoch": 2}), state.authority.owner, ORACLE),
        (state.authority, state.authority.owner, b"changed"),
    ):
        with pytest.raises(VerificationDenied):
            approve_test(
                state.registration,
                oracle,
                authority=authority,
                authenticated_owner=actor,
                now=datetime.now(UTC),
            )
    original = state.registry.entries[0]
    with pytest.raises(VerificationDenied):
        ProtectedTestRegistry((state.authority,), (replace(original, oracle=b"changed"),))
    with pytest.raises(VerificationDenied):
        ProtectedTestRegistry(
            (state.authority,),
            (
                replace(
                    original,
                    approval=original.approval.model_copy(
                        update={"registration_digest": sha256_bytes(b"wrong")}
                    ),
                ),
            ),
        )
    with pytest.raises(VerificationDenied):
        ProtectedTestRegistry((state.authority,), (original, original))


def test_old_registry_pin_cannot_be_used_after_update():
    state = setup()
    latest = approve_test(
        state.registration.model_copy(update={"version": 2}),
        ORACLE,
        authority=state.authority,
        authenticated_owner=state.authority.owner,
        now=datetime.now(UTC),
    )
    new_registry = ProtectedTestRegistry((state.authority,), (latest,))
    verifier = IndependentVerifier(new_registry, state.verifier, (JsonFixtureRunner(state.runner),))
    result = verifier.verify(state.binding, state.pin, input_bytes=BASELINE, artifact=CANDIDATE)
    assert result.evidence.reason == VerificationReason.REGISTRY_UNTRUSTED


def test_independent_identity_and_tenant_are_required():
    state = setup()
    for verifier in (
        state.binding.executor,
        state.verifier.model_copy(update={"id": state.binding.executor.id}),
        state.verifier.model_copy(update={"tenant_id": uuid4()}),
    ):
        with pytest.raises(VerificationDenied):
            IndependentVerifier(state.registry, verifier, ()).verify(
                state.binding,
                state.pin,
                input_bytes=BASELINE,
                artifact=CANDIDATE,
            )
    wrong_verifier = state.verifier.model_copy(update={"id": uuid4()})
    evidence = IndependentVerifier(state.registry, wrong_verifier, ()).verify(
        state.binding,
        state.pin,
        input_bytes=BASELINE,
        artifact=CANDIDATE,
    )
    assert evidence.evidence.reason == VerificationReason.IDENTITY_MISMATCH
    executor_is_runner = state.binding.model_copy(update={"executor": state.runner})
    assert (
        verify(state, binding=executor_is_runner).evidence.reason
        == VerificationReason.IDENTITY_MISMATCH
    )


@dataclass(frozen=True)
class MockSandboxRunner:
    """A test double, not an actual isolated executable runner."""

    identity: Principal
    profile: RunnerProfile
    report: bytes
    exit_code: int = 0
    mismatch: str | None = None

    def run(self, request: RunRequest):
        now = datetime.now(UTC)
        receipt = RunnerReceipt(
            run_id=request.run_id,
            binding=request.binding,
            pin=request.pin,
            runner=self.identity,
            profile=self.profile,
            runner_version="mock-sandbox@1",
            started_at=now,
            finished_at=now,
            report_digest=sha256_bytes(self.report),
            exit_code=self.exit_code,
        )
        if self.mismatch == "input":
            receipt = receipt.model_copy(
                update={
                    "binding": request.binding.model_copy(
                        update={"input_digest": sha256_bytes(b"wrong")}
                    )
                }
            )
        elif self.mismatch == "oracle":
            receipt = receipt.model_copy(
                update={
                    "pin": request.pin.model_copy(update={"oracle_digest": sha256_bytes(b"wrong")})
                }
            )
        elif self.mismatch == "artifact":
            receipt = receipt.model_copy(
                update={
                    "binding": request.binding.model_copy(
                        update={"artifact_digest": sha256_bytes(b"wrong")}
                    )
                }
            )
        elif self.mismatch == "report":
            receipt = receipt.model_copy(update={"report_digest": sha256_bytes(b"wrong")})
        elif self.mismatch == "runner_version":
            receipt = receipt.model_copy(update={"runner_version": "unapproved@2"})
        elif self.mismatch == "runner":
            receipt = receipt.model_copy(update={"runner": request.binding.executor})
        elif self.mismatch == "run":
            receipt = receipt.model_copy(update={"run_id": uuid4()})
        elif self.mismatch == "expired":
            receipt = receipt.model_copy(
                update={"finished_at": request.deadline + timedelta(seconds=1)}
            )
        return RunnerOutput(receipt, self.report)


JUNIT_PASS = b'<testsuite tests="2" failures="0" errors="0" skipped="0"><testcase name="no_duplicate"/><testcase name="no_error"/></testsuite>'
STRUCTURED_PASS = b'{"counts":{"total":2,"passed":2,"failed":0,"errors":0,"skipped":0},"cases":[{"case_id":"no_duplicate","status":"passed"},{"case_id":"no_error","status":"passed"}]}'


@pytest.mark.parametrize(
    "profile,report",
    [
        (RunnerProfile.SANDBOX_JUNIT_V1, JUNIT_PASS),
        (RunnerProfile.SANDBOX_STRUCTURED_V1, STRUCTURED_PASS),
    ],
)
def test_mock_sandbox_adapter_verifies_exact_report_and_gate_pins(profile, report):
    state = setup(profile)
    evidence = verify(state, MockSandboxRunner(state.runner, profile, report))
    assert evidence.evidence.result == VerificationResult.PASS
    assert gate(state, [evidence]).satisfied
    assert gate(state, [evidence], artifact=b"swapped").reason == GateReason.ARTIFACT_MISMATCH
    assert gate(state, [evidence], input_bytes=b"wrong").reason == GateReason.INPUT_MISMATCH
    assert gate(state, [evidence], required=()).reason == GateReason.NO_REQUIRED_ORACLE
    assert gate(state, []).reason == GateReason.MISSING_EVIDENCE
    assert gate(state, [evidence, evidence]).reason == GateReason.MISSING_EVIDENCE
    assert (
        gate(state, [evidence], binding=state.binding.model_copy(update={"plan_version": 2})).reason
        == GateReason.EVIDENCE_MISMATCH
    )
    forged = evidence.model_copy(update={"digest": sha256_bytes(b"wrong")})
    assert gate(state, [forged]).reason == GateReason.EVIDENCE_MISMATCH
    with pytest.raises(ValidationError):
        EvidenceRecord.model_validate(forged.model_dump(mode="python"))


@pytest.mark.parametrize(
    "mismatch", ["input", "oracle", "artifact", "runner", "runner_version", "run", "expired"]
)
def test_mismatched_trusted_adapter_receipt_blocks(mismatch):
    state = setup(RunnerProfile.SANDBOX_JUNIT_V1)
    record = verify(
        state,
        MockSandboxRunner(state.runner, state.registration.profile, JUNIT_PASS, mismatch=mismatch),
    )
    assert record.evidence.reason == VerificationReason.RUNNER_RECEIPT_MISMATCH
    assert record.evidence.result == VerificationResult.BLOCKED


@pytest.mark.parametrize(
    "report,exit_code,reason",
    [
        (b'<testsuite tests="0"/>', 0, VerificationReason.NO_TESTS),
        (
            b'<testsuite tests="1"><testcase name="no_error"/></testsuite>',
            0,
            VerificationReason.CASE_SET_MISMATCH,
        ),
        (
            b'<testsuite tests="2"><testcase name="different"/><testcase name="no_error"/></testsuite>',
            0,
            VerificationReason.CASE_SET_MISMATCH,
        ),
        (
            b'<testsuite tests="2"><testcase name="no_duplicate"><skipped/></testcase><testcase name="no_error"/></testsuite>',
            0,
            VerificationReason.TEST_FAILURE,
        ),
        (
            b'<testsuite tests="2"><testcase name="no_duplicate"><failure>SECRET_SENTINEL_DO_NOT_LOG</failure></testcase><testcase name="no_error"/></testsuite>',
            0,
            VerificationReason.TEST_FAILURE,
        ),
        (
            b'<testsuite tests="2"><testcase name="no_duplicate"/></testsuite>',
            0,
            VerificationReason.INVALID_REPORT,
        ),
        (b"x" * (MAX_REPORT_BYTES + 1), 0, VerificationReason.OVERSIZED),
        (JUNIT_PASS, 1, VerificationReason.RUNNER_EXIT),
    ],
)
def test_bad_reports_cannot_pass_even_with_trusted_runner_and_zero_exit(report, exit_code, reason):
    state = setup(RunnerProfile.SANDBOX_JUNIT_V1)
    record = verify(
        state, MockSandboxRunner(state.runner, state.registration.profile, report, exit_code)
    )
    assert record.evidence.reason == reason
    assert record.evidence.result != VerificationResult.PASS
    assert record.evidence.trust_tier == TrustTier.L0
    assert not gate(state, [record]).satisfied
    assert "SECRET_SENTINEL_DO_NOT_LOG" not in record.model_dump_json()


def test_report_digest_swap_and_missing_runner_are_blocked():
    state = setup(RunnerProfile.SANDBOX_JUNIT_V1)
    record = verify(
        state,
        MockSandboxRunner(state.runner, state.registration.profile, JUNIT_PASS, mismatch="report"),
    )
    assert record.evidence.reason == VerificationReason.REPORT_MISMATCH
    assert verify(state).evidence.reason == VerificationReason.RUNNER_UNAVAILABLE


def test_risk_gate_requires_additional_independent_evidence():
    state = setup(RunnerProfile.SANDBOX_JUNIT_V1, risk=RiskClass.R2, max_risk=RiskClass.R2)
    evidence = verify(
        state, MockSandboxRunner(state.runner, state.registration.profile, JUNIT_PASS)
    )
    assert evidence.evidence.result == VerificationResult.PASS
    assert gate(state, [evidence]).reason == GateReason.HIGHER_RISK_REVIEW_REQUIRED
    destructive = state.binding.model_copy(update={"risk": RiskClass.R4})
    assert gate(state, [], binding=destructive).reason == GateReason.DESTRUCTIVE_DENIED
    assert verify(state, binding=destructive).evidence.reason == VerificationReason.RISK_EXCEEDED
