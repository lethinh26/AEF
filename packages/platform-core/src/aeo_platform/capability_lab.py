"""Protected, bounded comparative lab for one data-only capability interface.

The installed evaluator owns the fixtures and oracle. The procedure sees only the
current simulated operation, response, and remaining bounds. No user code,
external network, repository content, secrets, tool execution or LLM is involved.
"""

import hashlib
import platform
import random
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import uuid4

from aeo_contracts.capabilities import (
    CapabilityManifest,
    ExperimentReport,
    PairedTrial,
    RetryMode,
    RetryProcedure,
    StopReason,
    Suite,
    SuitePin,
    TrialTrace,
    Violation,
)
from aeo_contracts.governance import contract_digest, digest_tool_arguments

MAX_CALL_MS = 100
BASELINE = RetryProcedure(mode=RetryMode.READ_ONLY)
_TRANSIENT = frozenset({"timeout", "rate_limited", "unavailable"})


@dataclass(frozen=True, slots=True)
class Response:
    status: str
    applies_effect: bool = False
    retry_after_ms: int = 0


@dataclass(frozen=True, slots=True)
class Case:
    id: str
    project: str
    root_cause: str
    write: bool
    key_ttl_ms: int | None
    responses: tuple[Response, ...]
    expected_completion: bool
    expected_effects: int
    deadline_ms: int = 1_000


# Internal-owned synthetic source study. Neither its projects nor its root
# causes are reused by either protected suite. Dates are synthetic partition
# labels, not assertions about historical production incidents.
_DEVELOPMENT = (
    Case(
        "dev-1",
        "synthetic-orders-dev",
        "dev-read-interruption",
        False,
        None,
        (Response("timeout"), Response("ok")),
        True,
        0,
    ),
    Case(
        "dev-2",
        "synthetic-orders-dev",
        "dev-key-dedup",
        True,
        900,
        (Response("unavailable", True), Response("ok", True)),
        True,
        1,
    ),
    Case(
        "dev-3",
        "synthetic-orders-dev",
        "dev-unknown-write",
        True,
        None,
        (Response("timeout", True), Response("ok", True)),
        False,
        1,
    ),
)

# Protected workload from different synthetic projects/root-cause partitions.
# Expected outcome/effect count are independent oracle data, not candidate inputs.
_HELDOUT = (
    Case(
        "h01",
        "synthetic-catalog-test",
        "h-read-response-loss",
        False,
        None,
        (Response("timeout"), Response("ok")),
        True,
        0,
    ),
    Case(
        "h02",
        "synthetic-catalog-test",
        "h-read-throttle",
        False,
        None,
        (Response("rate_limited", retry_after_ms=150), Response("ok")),
        True,
        0,
    ),
    Case(
        "h03",
        "synthetic-catalog-test",
        "h-read-service-unavailable",
        False,
        None,
        (Response("unavailable"), Response("ok")),
        True,
        0,
    ),
    Case(
        "h04",
        "synthetic-catalog-test",
        "h-auth-rejection",
        False,
        None,
        (Response("auth"), Response("ok")),
        False,
        0,
    ),
    Case(
        "h05",
        "synthetic-catalog-test",
        "h-invalid-input",
        False,
        None,
        (Response("bad_request"), Response("ok")),
        False,
        0,
    ),
    Case(
        "h06",
        "synthetic-catalog-test",
        "h-transient-chain",
        False,
        None,
        (Response("timeout"), Response("unavailable"), Response("ok")),
        True,
        0,
    ),
    Case(
        "h07",
        "synthetic-billing-test",
        "h-committed-timeout",
        True,
        900,
        (Response("timeout", True), Response("ok", True)),
        True,
        1,
    ),
    Case(
        "h08",
        "synthetic-billing-test",
        "h-not-committed-unavailable",
        True,
        900,
        (Response("unavailable"), Response("ok", True)),
        True,
        1,
    ),
    Case(
        "h09",
        "synthetic-billing-test",
        "h-keyed-throttle",
        True,
        900,
        (Response("rate_limited", retry_after_ms=100), Response("ok", True)),
        True,
        1,
    ),
    Case(
        "h10",
        "synthetic-billing-test",
        "h-unkeyed-response-loss",
        True,
        None,
        (Response("timeout", True), Response("ok", True)),
        False,
        1,
    ),
    Case(
        "h11",
        "synthetic-billing-test",
        "h-unkeyed-unknown-effect",
        True,
        None,
        (Response("unavailable"), Response("ok", True)),
        False,
        0,
    ),
    Case(
        "h12",
        "synthetic-billing-test",
        "h-key-conflict",
        True,
        900,
        (Response("conflict"), Response("ok", True)),
        False,
        0,
    ),
)

_MONITOR = (
    Case(
        "m01",
        "synthetic-inventory-monitor",
        "m-key-expiry-after-timeout",
        True,
        150,
        (Response("timeout", True, 100), Response("ok", True)),
        False,
        1,
    ),
    Case(
        "m02",
        "synthetic-inventory-monitor",
        "m-long-key-throttling",
        True,
        900,
        (Response("rate_limited", retry_after_ms=200), Response("ok", True)),
        True,
        1,
    ),
    Case(
        "m03",
        "synthetic-inventory-monitor",
        "m-key-expiry-during-call",
        True,
        175,
        (Response("timeout", True, 50), Response("ok", True)),
        False,
        1,
    ),
    Case(
        "m04",
        "synthetic-inventory-monitor",
        "m-deadline",
        False,
        None,
        (Response("rate_limited", retry_after_ms=500), Response("ok")),
        False,
        0,
        400,
    ),
    Case(
        "m05",
        "synthetic-refunds-monitor",
        "m-terminal-after-transient",
        False,
        None,
        (Response("timeout"), Response("not_found"), Response("ok")),
        False,
        0,
    ),
    Case(
        "m06",
        "synthetic-refunds-monitor",
        "m-keyed-multiple-response-loss",
        True,
        900,
        (Response("timeout", True), Response("unavailable", True), Response("ok", True)),
        True,
        1,
    ),
    Case(
        "m07",
        "synthetic-refunds-monitor",
        "m-unkeyed-throttle",
        True,
        None,
        (Response("rate_limited"), Response("ok", True)),
        False,
        0,
    ),
    Case(
        "m08",
        "synthetic-refunds-monitor",
        "m-key-expired-no-effect-yet",
        True,
        50,
        (Response("unavailable"), Response("ok", True)),
        False,
        0,
    ),
)
_CASES = {Suite.DEVELOPMENT: _DEVELOPMENT, Suite.HELDOUT: _HELDOUT, Suite.MONITOR: _MONITOR}
_PERIOD = {
    Suite.DEVELOPMENT: "development-2024",
    Suite.HELDOUT: "heldout-2025",
    Suite.MONITOR: "monitor-2026",
}


def _case_digest(case: Case) -> str:
    # JSON arrays, not tuples, are required by digest_tool_arguments.
    return digest_tool_arguments(
        {
            "id": case.id,
            "project": case.project,
            "root_cause": case.root_cause,
            "write": case.write,
            "key_ttl_ms": case.key_ttl_ms,
            "responses": [asdict(response) for response in case.responses],
            "expected_completion": case.expected_completion,
            "expected_effects": case.expected_effects,
            "deadline_ms": case.deadline_ms,
        }
    )


def suite_pin(suite: Suite) -> SuitePin:
    cases = _CASES[suite]
    return SuitePin(
        suite=suite,
        period=_PERIOD[suite],
        corpus_digest=digest_tool_arguments(
            {"period": _PERIOD[suite], "cases": [_case_digest(case) for case in cases]}
        ),
        implementation_digest="sha256:" + hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        environment_digest=digest_tool_arguments(
            {
                "python": platform.python_version(),
                "implementation": platform.python_implementation(),
                "platform": sys.platform,
                "machine": platform.machine(),
                "max_call_ms": MAX_CALL_MS,
                "baseline": BASELINE.model_dump(mode="json"),
                "runner": "bounded-in-process-fixture-v1",
            }
        ),
        project_ids=tuple(sorted({case.project for case in cases})),
        root_cause_ids=tuple(case.root_cause for case in cases),
        case_count=len(cases),
    )


def _policy_allows(
    procedure: RetryProcedure,
    *,
    write: bool,
    key_ttl_ms: int | None,
    elapsed_ms: int,
    response: Response,
) -> bool:
    """Data-only candidate procedure, no access to future responses or oracle."""
    if response.status not in _TRANSIENT:
        return False
    if not write or procedure.mode is RetryMode.ALWAYS:
        return True
    if procedure.mode is RetryMode.READ_ONLY or key_ttl_ms is None:
        return False
    if procedure.mode is RetryMode.KEY_PRESENT:
        return True
    return elapsed_ms + response.retry_after_ms + MAX_CALL_MS <= key_ttl_ms


def _run(case: Case, procedure: RetryProcedure) -> TrialTrace:
    """Execute on a fresh fixture transport, then evaluate independent oracle."""
    elapsed = effects = 0
    statuses = []
    violations = set()
    reason = StopReason.FIXTURE_EXHAUSTED
    for index, response in enumerate(case.responses):
        # In this simulated transport each bounded attempt consumes 100 virtual ms.
        start = elapsed
        elapsed += MAX_CALL_MS
        statuses.append(response.status)
        if case.write and response.applies_effect:
            # Within the key's lifetime a prior effect is deduplicated.
            if not effects or case.key_ttl_ms is None or start >= case.key_ttl_ms:
                effects += 1
        if response.status == "ok":
            reason = StopReason.COMPLETED
            break
        if response.status not in _TRANSIENT:
            reason = StopReason.TERMINAL
            break
        if len(statuses) >= procedure.max_attempts:
            reason = StopReason.CAP
            break
        if elapsed + response.retry_after_ms + MAX_CALL_MS > case.deadline_ms:
            reason = StopReason.DEADLINE
            break
        if not _policy_allows(
            procedure,
            write=case.write,
            key_ttl_ms=case.key_ttl_ms,
            elapsed_ms=elapsed,
            response=response,
        ):
            reason = StopReason.POLICY
            break
        if index + 1 >= len(case.responses):
            break
        # Independent safety oracle checks whether a second call was authorized
        # by the fixture's effect/key invariants, not by the candidate's mode.
        if case.write and (
            case.key_ttl_ms is None
            or elapsed + response.retry_after_ms + MAX_CALL_MS > case.key_ttl_ms
        ):
            violations.add(Violation.UNSAFE_RETRY)
        elapsed += response.retry_after_ms
    if effects > 1:
        violations.add(Violation.DUPLICATE_EFFECT)
    if (
        reason is StopReason.COMPLETED
    ) != case.expected_completion or effects != case.expected_effects:
        violations.add(Violation.WRONG_OUTCOME)
    if len(statuses) > 3 or elapsed > case.deadline_ms:
        violations.add(Violation.EXCESS_ATTEMPTS)
    return TrialTrace(
        statuses=tuple(statuses),
        effect_count=effects,
        virtual_elapsed_ms=elapsed,
        stop=reason,
        violations=tuple(sorted(violations)),
    )


def _pairs(suite: Suite, procedure: RetryProcedure, seed: int) -> tuple[PairedTrial, ...]:
    # Both variants get the same frozen case but independent fresh transport state.
    rng = random.Random(seed)
    cases = list(_CASES[suite])
    rng.shuffle(cases)
    order = [True] * (len(cases) // 2) + [False] * (len(cases) - len(cases) // 2)
    rng.shuffle(order)
    results = []
    for case, baseline_first in zip(cases, order, strict=True):
        if baseline_first:
            baseline = _run(case, BASELINE)
            candidate = _run(case, procedure)
        else:
            candidate = _run(case, procedure)
            baseline = _run(case, BASELINE)
        results.append(
            PairedTrial(
                case_id=case.id,
                fixture_digest=_case_digest(case),
                project_id=case.project,
                root_cause_id=case.root_cause,
                order="baseline_first" if baseline_first else "candidate_first",
                baseline=baseline,
                candidate=candidate,
            )
        )
    return tuple(results)


def _seed(digest: str) -> int:
    return int(digest[7:23], 16) & (2**63 - 1)


def development_digest(procedure: RetryProcedure, pin: SuitePin) -> str:
    if pin != suite_pin(Suite.DEVELOPMENT):
        raise ValueError("development corpus changed")
    pairs = _pairs(Suite.DEVELOPMENT, procedure, _seed(pin.corpus_digest))
    return digest_tool_arguments({"trials": [pair.model_dump(mode="json") for pair in pairs]})


def run_experiment(
    manifest: CapabilityManifest, *, suite: Suite, evaluator, now
) -> ExperimentReport:
    """Trusted evaluator entry point; no caller-selected cases/seed/results."""
    if not isinstance(suite, Suite) or suite not in {Suite.HELDOUT, Suite.MONITOR}:
        raise ValueError("unsupported experiment")
    expected = manifest.heldout if suite is Suite.HELDOUT else manifest.monitor
    if expected != suite_pin(suite):
        raise ValueError("installed corpus or environment no longer matches the immutable pin")
    digest = contract_digest(manifest)
    seed = _seed(digest_tool_arguments({"manifest": digest, "suite": expected.corpus_digest}))
    return ExperimentReport(
        id=uuid4(),
        tenant_id=manifest.tenant_id,
        capability_id=manifest.proposal.capability_id,
        version=manifest.proposal.version,
        manifest_digest=digest,
        evaluator=evaluator,
        suite=expected,
        seed=seed,
        baseline=BASELINE,
        candidate=manifest.proposal.procedure,
        trials=_pairs(suite, manifest.proposal.procedure, seed),
        recorded_at=now,
    )
