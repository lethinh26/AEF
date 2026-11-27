# Native runtime integration (M-03 / S-02)

## Worker service

Use `aeo_platform.runtime_service.create_native_runtime(sessions,
provider_grants=..., secret_resolver=..., registered_tools=...)` at trusted
worker startup. This concrete composition installs the live PostgreSQL
authority snapshot loader, budget ledger, per-operation PostgreSQL permit
store, native protocol dispatcher, tenant credential broker, system DNS
resolver and the existing IP-pinned HTTPS transport. Construction does not
contact providers or read credentials.

The scheduler calls `await runtime.run(binding, task)` with an authenticated
`RuntimeBinding` and a `RuntimeTask` assembled by a trusted context collector.
The binding pins the run, mission, goal and asset IDs; principal; plan,
warrant, policy and authority epoch; provider identity, version and digest;
the exact claimed resource lease ID and monotonic fence. The production
factory denies absent or stale lease pins. The scheduler claim and heartbeat
remain the responsibility of a trusted worker supervisor.
The caller must not supply model-generated authorization, run IDs, data
classification, or provider configuration. Only an active, current
EXECUTING mission is admitted. The outcome is a transient candidate or a
closed stop reason, never an acceptance, delivery or verified success.

## Required operator inputs

- `ProviderGrantSource.resolve(session, binding)` returns an operator-approved
  `ApprovedProvider` (existing profile, verified native probe and
  `InvocationGrant`). The supplied `ProtectedProviderRegistry` is an
  immutable, explicit allowlist; absent grants deny. For live profile edits,
  use an authenticated durable grant source and increment the authority epoch.
  Profile, principal, mission, asset, data class, region, retention-policy
  digest, cost ceiling, pricing version, expiry and token limits are pinned.
  A probe older than 24 hours or a changed authority epoch is rejected.
- `SecretResolver.resolve(tenant_id, reference)` is the protected operator
  vault adapter. The concrete `TenantProviderBroker` resolves only the
  approved tenant/profile refs, rechecks live authority before and after
  endpoint DNS pinning, validates the bearer and uses an in-process lease
  expiring within 30 seconds. No credential cache or environment fallback.
  A lease is not a separately minted short-lived credential at the remote
  provider. The vault must implement tenant-level access control and rotation.
- `RuntimeTool` adapters are installed trusted code. Each has a closed frozen
  argument model, declared action kind, `prepare(binding, access, arguments)`
  returning the actual canonical `ActionTarget`, and
  `resolve_facts(session, request=..., phase=..., arguments=...)` returning
  measured `RuntimeFacts`. Both resolution paths must be read-only and
  bounded. Facts must derive from actual isolation, scope, paths, preimages,
  lease state and resource quote, not from model input. The execute method
  receives the same normalized arguments and live claimed permit, plus
  `current()` for polling the execution fence. Return
  `ToolExecutionResult(output=RuntimeToolOutput(...), actual=BudgetUnits(...),
  cost_measured=...)` using measured execution data. The registry supports
  read, branch-patch and run-tests action kinds; no shell, network, delivery or
  implicit default tools. Actual sandbox/tool implementations are separate.

## Execution invariants

Each provider request performs a fresh authority check and egress scan, then
commits reserve, claim and metadata intent in one PostgreSQL transaction
before sending any request. The hold covers tenant-month, goal-month and
mission accounts. Goal-version spending caps, mission and grant limits,
current epoch and account availability are checked. Stable operation IDs
derived from the trusted run ID and turn forbid replay. Provider credentials
remain within the broker and transport. The existing strict HTTPS transport
retains its 4 KiB probe default; the runtime explicitly opts in to a 128 KiB
upper request bound, narrowed by each grant.

Provider admission and budget claim check the live resource lease in the
same database transaction. Tool permit authorization, atomic claim and
execution polling also check the persisted lease. The optional low-level
adapters without a lease are retained for isolated tests and must not be
used as an alternative production composition.

The native protocol accepts one choice and at most one native function call
per turn, exact model name, strict object arguments, matching call IDs and
known tools. Reject legacy function calls, parallel tools, duplicate JSON
keys, malformed/overlarge responses, unknown or out-of-scope tools, duplicate
IDs, repeated proposals, unsupported finish reasons and usage overrun.
Only assistant and tool messages are appended to the conversation. No model
content is promoted to system instructions. Independent egress checks cover
public/internal classification, secret and PII patterns, sensitive field
names, known credential literals, secret references and control characters.
Unknown/restricted data is denied; the scan supplements trusted data
classification and provider contract policy, not a proof of absence of
all sensitive information.

Each registered tool call uses a distinct durable
`PostgresAuthorizationStore`, `GatewayAuthorizer.authorize` and atomic
claim. The tool is not invoked without a committed permit, current authority,
matching request and normalized-argument digest. Execution is bounded by
the claimed reservation's time and mission deadline. Adapters must poll the
live fence, use cancellable isolated operations, and enforce their own
external/process termination; asyncio cannot kill an uncooperative process.
The tool's measured result settles the actual held reservation and records
outcome. A failed/uncertain execution is marked for reconciliation and is
not retried. Egress-rejected results are accounted but never forwarded.

Provider settlement charges the entire conservative price hold for
unmeasured attempts, including failures; greater reported usage is charged
and an overrun stops the run. Provider token counts and pricing calculations
are not authenticated billing. Input byte/framing estimation and maximum
output tokens are not a guarantee of the external provider's actual bill.
Transport attempts are bounded by current warrant/grant/mission expiry,
local request/step limits and per-request timeout. No automatic retry,
fallback, streaming, resume or delivery. Cancel or ambiguous commit may
leave a durable started hold for reconciliation, never an automatically
released budget or replayed request. Revocation prevents further admission
and consumption of stale results but cannot undo a request already sent.

Audit events contain IDs, digests, versions, status/reason, bounded usage
and resource metadata; no raw prompts, responses, function arguments,
tool results, secret values or secret references. Avoid logging locals,
repr of arbitrary SDK exceptions or serialized transient tasks/outcomes.
The candidate is returned only to the trusted caller for independent
verification. Persistence of artifacts is outside this loop.

## Verification and deployment boundary

Run the scoped tests with the project interpreter:

```
python -m pytest -q packages/platform-core/tests/test_native_runtime.py packages/platform-core/tests/test_native_runtime_integration.py
```

Database tests require the existing explicit disposable migrated PostgreSQL
fixture via `AEO_TEST_DATABASE_URL`. The composed test exercises real
mission/goal/policy snapshots, warrant, permit, reservation, claim, settlement
and audit records, with injected synthetic provider, vault, DNS and tool
adapters. The other DB cases verify provider commitment before dispatch,
replay and cumulative budget denial, overrun blocking, cancellation state
and conservative failure settlement. The unit suite covers native protocol,
scope/egress, revocation, malformed calls and hard bounds. No real provider,
production credential, live DNS or network connection is used in these tests.

Deploy with trusted scheduler identity, approved profile/grant provisioning,
tenant vault implementation, classified context assembly, actual sandbox
adapters and OS egress controls. This service does not start workers, publish
API routes, mint external credentials, configure a vault or attest Docker.
Live provider TLS compatibility, external billing reconciliation, physical
provider region/retention assurances and real isolated tool acceptance
require separate authorized deployment validation.

Lease-fence regression (2026-11-27): the combined native-runtime, resource-
lease and Git workspace suites passed 64/64 on disposable PostgreSQL and
real Git/Docker, with controlled provider responses. Three lease-loss cases
cover provider response, permit claim and execution polling; the workspace
test carries a claimed scheduler lease. A previous combined run had one
intermittent TOOL_DENIED in the existing composed runtime test (63 passed);
that test passed alone and the full rerun passed. Root cause was not
established; diagnostic metadata is retained on future assertion failure.
No TTL or policy relaxation was made. This is not proof of supervised
worker heartbeat, physical stop or process-loss recovery.
