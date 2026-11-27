# Verification and approved test registry integration

Foundation for M-07 and V-01–V-04. This does not establish production readiness,
execute arbitrary repository code, grant writes, or promote a mission.

## Interfaces

- `aeo_contracts.verification`: frozen typed owner authority, TestRegistration,
  TestApproval, RegistryPin, VerificationBinding, RunnerReceipt, TestCounts,
  ParsedTestResult, VerificationEvidence and EvidenceRecord. SHA-256 digests
  have the canonical `sha256:<64 lowercase hex>` format.
- `aeo_platform.verification.approve_test(registration, oracle, authority=...,
  authenticated_owner=..., now=...)`: creates an owner-approved registration
  only from the current active tenant/asset owner's authenticated principal.
  RegistryPin binds the command reference, version, registration digest and
  oracle digest. TestRegistration pins runner identity, runner version,
  verifier identity, allowed risk, exact required case IDs and deadline.
- `ProtectedTestRegistry(authorities, entries)`: immutable current snapshot
  loaded by trusted services, with no runtime mutation methods. Exactly one
  current registration per tenant/asset/command ref. Changing the registration,
  oracle, or owner authority invalidates previous pins. The oracle lives in
  protected owner-controlled custody outside the executor workspace.
- `IndependentVerifier(registry, identity, runners).verify(binding, pin,
  input_bytes=..., artifact=...)`: resolves the exact pinned registry entry,
  checks independent tenant service identities, recomputes actual input,
  candidate and oracle hashes, dispatches only the registered runner profile,
  verifies receipt identity/version, run ID, binding, deadline and actual
  report hash, then reconciles the report and required case inventory.
- `TrustedRunner.run(RunRequest) -> RunnerOutput`: operator-installed adapter
  boundary. The adapter receives only pinned bytes/metadata, never a shell
  command, arbitrary args or path chosen by an agent. It must independently
  verify the exact mounted input/oracle/candidate bytes before running tests
  and bind its authenticated receipt to the actual execution.
- `evaluate_verification_gate(registry, binding, required, records,
  input_bytes=..., artifact=...)`: advisory gate for the VERIFYING phase.
  Rehashes actual bytes and evidence record, rechecks current registration
  pin, exact mission/goal/plan/policy/warrant/authority epoch, verifier and
  runner identities, runner version, approved case-set digest, count and
  receipt time. Every required suite needs exactly one current terminal
  record. R0/R1 require L1 real sandbox evidence; fixture results never
  satisfy a mission gate. R2/R3 require additional independent review/L2
  mechanisms not implemented here; R4 denied. Even a satisfied gate is
  not authorization for delivery, PR creation, deployment or promotion.

## Result formats and limits

The structured runner result is strict JSON containing `counts` (total,
passed, failed, errors, skipped, xfailed, xpassed; the last two default to 0)
and `cases` (case_id/status). Every declared count must equal the actual
case outcomes, with unique IDs. Duplicate keys, unsupported fields,
nonfinite numbers, oversized and excessively nested structures are rejected.

The JUnit parser accepts a strict subset: testsuites/testsuite wrappers,
testcase with classname/name, optional failure/error/skipped outcomes,
ordinary properties and output leaves. It derives stable case IDs as
`classname::name` (or name when no classname), reconciles every declared
count including nested aggregates, and requires a declared test count
on each suite. Disabled/unknown outcomes, ambiguous retry elements, DTD,
entities, comments/CDATA, external/unknown XML namespaces, nested output
elements, custom processing instructions and malformed data fail closed.
An xfail encoded as a skipped result is rejected for passing. JUnit cannot
recover xpass status if the exporter silently reports it as success;
the trusted runner must enforce strict xfail (including xpass rejection)
or use the structured format with explicit xpassed/xfail statuses.
Neither format permits zero tests, partial inventory, skips, expected failures,
unexpected passes, or a nonzero runner exit to yield PASS.

Limits: 4 MiB each input/candidate, 256 KiB oracle, 512 KiB report, at most
2,000 cases, XML depth/node and JSON depth/node bounds. A production storage
adapter must enforce byte limits during streaming reads before allocating
the complete bytes. No raw test messages, hidden case IDs, candidate bytes or
oracle contents are emitted in the sealed evidence. Counts and hashes are
retained; the digest is a consistency check, not a cryptographic signature.

## Executable isolated fixture

`JsonFixtureRunner` performs real, bounded declarative assertions against
JSON object data. It only supports object-key paths and equals/absent
operations from an owner-approved JSON oracle. It never evaluates code,
runs shell/process commands, reads candidate file paths, accesses credentials
or contacts a network. Tests run a failing baseline and passing candidate,
negative type comparisons, malformed and duplicate-key data, and check
artifact/oracle/report digest bindings. This is data-only isolation in the
verifier's process, not an OS sandbox for untrusted executable code.

From the repository root:

```powershell
.venv\Scripts\python.exe -m pytest packages/platform-core/tests/test_verification_reports.py packages/platform-core/tests/test_independent_verification.py -q
```

Actual fixture assertions and real parser/hash operations run in these tests;
the sandbox/CI adapter is a test double only. The suite verifies that the
fixture profile cannot satisfy the mission gate. No external calls are made.

## Required production integration (still open)

1. Resolve authenticated owner/verifier/runner/executor identities and current
   membership/asset authority through trusted stores; do not deserialize these
   from model arguments. Store registry versions, approval records, revocation
   and oracle bytes outside executor write scope. The immutable in-memory
   snapshot does not itself enforce process ACLs or durable authorization.
2. Connect a hardened sandbox/owner CI runner with pinned environment and
   toolchain, non-privileged process, no ambient credentials/network, read-only
   owner oracle mount, CPU/memory/output/time limits, controlled cancellation
   and strict test configuration. Runner receipt must reflect actual mounted
   bytes and executed tests. This module checks receipt deadline but cannot
   interrupt an arbitrary blocking adapter; sandbox runner must enforce it.
3. Use bounded artifact reads from tenant-scoped immutable/versioned storage
   and preserve report digest plus securely retained report artifact under
   restricted access and retention/redaction policy. Store verifier-produced
   EvidenceRecord in append-only authenticated custody. No durable evidence
   table or signature/attestation implementation is introduced here.
4. Supply complete required pins and current terminal evidence from the
   trusted mission store; never select only earlier passing attempts. Recheck
   current authority and artifact digest atomically at mission transition,
   then separately enforce policy, budget, approvals and delivery PEP.
   Add baseline/repair lifecycle, outcome evidence and higher-risk operational
   gates. Do not mark V-01–V-04 or M-07 end-to-end complete based solely on this
   bounded foundation or mocked sandbox tests.
