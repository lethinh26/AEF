"""Deterministic, bounded data-only fixture runner.

This runner executes actual assertions against candidate JSON bytes without
loading candidate code, spawning processes, accessing files, or using a network.
It is deliberately not a sandbox for untrusted executable repository code.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Literal

from aeo_contracts.governance import FrozenContract, Principal
from aeo_contracts.verification import (
    MAX_ARTIFACT_BYTES,
    MAX_ORACLE_BYTES,
    MAX_TESTS,
    CaseID,
    ParsedTestResult,
    RunnerProfile,
    RunnerReceipt,
    TestCaseResult,
    TestStatus,
)
from pydantic import (
    Field,
    FiniteFloat,
    StrictBool,
    StrictInt,
    StrictStr,
    StringConstraints,
    model_validator,
)

from aeo_platform.test_reports import InvalidTestReport, counts_from_cases, parse_json_bytes
from aeo_platform.verification import RunnerOutput, RunRequest, sha256_bytes

JSONScalar = StrictStr | StrictBool | StrictInt | Annotated[FiniteFloat, Field(strict=True)] | None
PathPart = Annotated[str, StringConstraints(min_length=1, max_length=128)]
_MISSING = object()


class FixtureCase(FrozenContract):
    case_id: CaseID
    path: tuple[PathPart, ...] = Field(min_length=1, max_length=12)
    operator: Literal["equals", "absent"]
    expected: JSONScalar = None

    @model_validator(mode="after")
    def validate_operator(self):
        if self.operator == "absent" and "expected" in self.model_fields_set:
            raise ValueError("Absent assertion cannot specify expected value")
        if self.operator == "equals" and "expected" not in self.model_fields_set:
            raise ValueError("Equals assertion requires expected value")
        return self


class FixtureOracle(FrozenContract):
    cases: tuple[FixtureCase, ...] = Field(min_length=1, max_length=MAX_TESTS)

    @model_validator(mode="after")
    def distinct_cases(self):
        if len(set(case.case_id for case in self.cases)) != len(self.cases):
            raise ValueError("Fixture case IDs must be unique")
        return self


def _assert_case(candidate: object, case: FixtureCase) -> bool:
    value = candidate
    for key in case.path:
        if not isinstance(value, dict) or key not in value:
            value = _MISSING
            break
        value = value[key]
    if case.operator == "absent":
        return value is _MISSING
    return type(value) is type(case.expected) and value == case.expected


@dataclass(frozen=True, slots=True)
class JsonFixtureRunner:
    identity: Principal

    @property
    def profile(self) -> RunnerProfile:
        return RunnerProfile.FIXTURE_JSON_V1

    def run(self, request: RunRequest) -> RunnerOutput:
        if (
            request.registration.profile != self.profile
            or request.registration.runner_version != "json-fixture@1"
        ):
            raise ValueError("Fixture runner cannot execute arbitrary profiles")
        if (
            request.registration.runner_id != self.identity.id
            or self.identity.tenant_id != request.binding.tenant_id
            or sha256_bytes(request.input_bytes) != request.binding.input_digest
            or sha256_bytes(request.artifact) != request.binding.artifact_digest
            or sha256_bytes(request.oracle) != request.pin.oracle_digest
            or request.registration.digest != request.pin.registration_digest
        ):
            raise ValueError("Fixture inputs do not match the approved run")
        if datetime.now(UTC) > request.deadline:
            raise ValueError("Fixture run expired")
        started = datetime.now(UTC)
        oracle = FixtureOracle.model_validate(
            parse_json_bytes(request.oracle, max_bytes=MAX_ORACLE_BYTES)
        )
        if {case.case_id for case in oracle.cases} != set(request.registration.required_case_ids):
            raise ValueError("Protected fixture differs from approved case set")
        try:
            candidate = parse_json_bytes(request.artifact, max_bytes=MAX_ARTIFACT_BYTES)
            if not isinstance(candidate, dict):
                raise InvalidTestReport("Fixture candidate must be a JSON object")
        except InvalidTestReport:
            cases = tuple(
                TestCaseResult(case_id=case.case_id, status=TestStatus.ERROR)
                for case in oracle.cases
            )
        else:
            cases = tuple(
                TestCaseResult(
                    case_id=case.case_id,
                    status=TestStatus.PASSED
                    if _assert_case(candidate, case)
                    else TestStatus.FAILED,
                )
                for case in oracle.cases
            )
        parsed = ParsedTestResult(counts=counts_from_cases(cases), cases=cases)
        report = parsed.model_dump_json().encode("utf-8")
        receipt = RunnerReceipt(
            run_id=request.run_id,
            binding=request.binding,
            pin=request.pin,
            runner=self.identity,
            profile=self.profile,
            runner_version="json-fixture@1",
            started_at=started,
            finished_at=datetime.now(UTC),
            report_digest=sha256_bytes(report),
            exit_code=0 if parsed.counts.all_passed else 1,
        )
        return RunnerOutput(receipt=receipt, report=report)
