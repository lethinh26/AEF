# Mission state foundation (M-01 / M-09 / M-10)

This change implements a durable mission aggregate, typed proposal and exact
canonical lifecycle with evidence gates, version pins and checkpoint history.
It adds no worker executor, agent, tool, approval endpoint or live connector.

## Registration and migration

The prime coordinated the revision as `0011_mission_state`, after
`0010_discovery_assessments` (which follows budget revision 0009). Import
`aeo_platform.mission_models` in `infra/migrations/env.py` before reading
`Base.metadata`; the new service imports its models automatically.

The migration creates `missions.missions`, `missions.mission_versions`,
`missions.mission_events` and `missions.checkpoints`. It uses the existing
goal, goal-version, asset and optional opportunity foreign keys. A deferred
composite FK pins the current proposal/plan version to the corresponding
immutable version row. Tenant-scoped composite FKs pin history to the same
mission/version; a goal-version FK and separate tenant-goal FK prevent a
mission from silently attaching to a different charter or tenant.

PostgreSQL triggers reject UPDATE on version, mission event and checkpoint
history. Normal application operations never delete history. Database-role
permissions must still deny DELETE/TRUNCATE/direct state writes to normal
callers and protect the existing infra audit/outbox tables; privileged
retention/deletion is not implemented. Downgrade drops the mission history
and aggregate, and must not be used to reset state.

## Contracts and API

`aeo_contracts.missions` defines immutable Pydantic contracts:
`MissionSpec`, target, criteria, constraints, resources, requested
permissions, outcome measurement, transition commands, verification evidence,
checkpoint, gate context and immutable view/event contracts. These are
typed proposal/record formats. No flag in a proposal is a grant.

V0 scope choices: one resolved UUID asset, one current goal/version, full
40/64-hex Git commit, pinned base branch, read-only or dedicated `aeo/`
sandbox branch-only requests, report or PR delivery. The taxonomy normalizes
the illustrative bugfix to REPAIR and supports INVESTIGATE_AND_REPAIR. The
YAML examples use illustrative IDs/short SHAs; ingress must resolve and
normalize those references rather than treating sample strings as valid
authoritative IDs. Required criteria reference registered verifiers, not
shell commands. Explicit max cost (integer micro-USD), steps, model requests,
elapsed time, repair cycles and changed files are bounded. A contact must be
an active member of the mission tenant; the goal charter must contain the
asset and outcome metrics, requested autonomy and monetary cap. Unresolved
or stale goal versions deny new progress.

Import `aeo_platform.missions` for internal service operations:

- `create_mission(session, actor=..., command=CreateMissionCommand(...),
  resolver=...)`: creates PROPOSED with immutable version 1 and no warrant.
- `revise_proposed_mission(session, actor=..., command=ReviseMissionCommand(...),
  resolver=...)`: appends a version while still PROPOSED; the mission,
  tenant, goal/version, asset and opportunity identity cannot change.
- `transition_mission(session, actor=..., mission_id=...,
  command=TransitionCommand(...), resolver=...)`: validates exact state
  edge, expected row revision and trusted gates before updating.
- `record_mission_checkpoint(session, actor=..., mission_id=...,
  command=CheckpointCommand(...), resolver=...)`: appends a checkpoint,
  increments the row revision and records an event. It does not resume work.
- `get_mission`, `get_mission_version`, `list_mission_events`,
  `list_mission_checkpoints`: tenant-scoped reads; the trusted caller
  must enforce read ACLs. History lists accept bounded limit and sequence
  cursor. Never expose these internal services directly as unchecked APIs.

All mutations require a caller-owned transaction, take the tenant row lock
(FOR NO KEY UPDATE, same ordering as budget service) and use savepoints;
failed gate checks roll back gate-local transactional writes. All non-create
commands use `expected_row_version`. Update uses a real conditional
`WHERE row_version = expected` and rejects competing stale commands.
Within one tenant this deliberately serializes mutations; other tenants
may progress independently. Acquire tenant lock before goal/resource locks
in outer integration transactions.

Operation UUID and typed command digest plus actor are bound to one event
per mission. Exact retry returns a receipt for the original event and a
current snapshot, with `replayed=True`; it does not apply the mutation again.
A conflicting operation ID is rejected. Replays use a distinct read-only
gate to confirm current access. Commit the outer transaction before using
the result. Never interpret `EXECUTING`, `DELIVERING`, or an idempotent
receipt as permission to call a tool.

Every mutation appends a sequence-linked mission ledger row, the same
event ID in `infra.outbox_events` (aggregate type mission, row version as
aggregate sequence), and `infra.audit_events`, atomically with the state
change. Strict inserts fail on collision; no silent outbox suppression.
Events contain identifiers, fixed reason codes and input/spec/warrant,
evidence, artifact, checkpoint and gate digests. Verification evidence ID
and report digest reference the independently persisted evidence. No raw
objective, model prompts, tool args, credentials or gate payload in events.
Stored proposal text is subject to best-effort redaction checks; actual
tenant data classification/retention is still required.

## Trusted gate boundary

The `MissionGateResolver` protocol is required for every mutation, including
creation and replay. Its async `resolve(session, context=..., mission=...,
command=...)` returns `TrustedGateFacts` or None. The package provides
the resolver port, not a production execution resolver. The coordinated
proposal-only API may supply its owner/membership/ACL resolver for create,
revise and read-only replay; it does not supply execution gates. A missing,
failed, stale or mismatched resolver fails closed.

The adapter must derive actor identity and authority from real authenticated
session/service state and verified persisted records. Gate context pins
operation, actor, tenant, mission, goal/version, asset, current row and plan
version, state, target, spec digest and command digest. Facts are bound to
the context digest and database clock, with maximum 60-second validity.
For replay, only the current read authorization check is allowed; no
budget/approval mutations or external calls may be repeated.

`required_transition_checks(source, target)` exposes the exact gate
requirements. The adapter must actually establish each attested check.
For approval, supply a real D-01 eligibility PolicyDecision matching the
same actor and proposed warrant digest, with ACTIVE warrant (identical
candidate except status) on ALLOW. The warrant is checked against requested
scope, goal/version, plan version, principal, target, full commit, branch,
forbidden actions and protected paths. Future forward progress requires
a current authoritative policy decision and the exact active warrant.
The adapter must lock/compare current policy epoch, charter, ACL, controls
and revocation in the same transaction; historical stored warrant state
does not override actual revocation. Terminal cancellation/reconciliation
must work even when a goal or warrant is revoked.

On execution/repair/delivery gates, integrate the existing durable budget
ledger, active resource lease, validated plan, sandbox attestation and
actual action intent; do not accept model-declared facts. All actual
tool calls must still use GatewayAuthorizer/PEP with freshly checked permits.
No connector is implemented in this assignment.

For verification, load a real independent verifier report for the exact
observed artifact and pinned acceptance criteria. Required criteria must
all pass; test passes need positive test count; executor identity cannot
self-verify. The gate must validate artifact existence/digests, protected
paths, actual changed-file scope and verifier provenance. Repair is allowed
only for failed required criteria, while fresh budget/capacity remains,
up to the configured cap, and only for a new stable trusted failure
signature (any repeated prior repair signature rejects no-progress loops).
A repair return to execution must use a current checkpoint and require
a newer checkpoint before next verification. Delivery gates recheck the
verified artifact digest and actual policy/approval binding; awaiting
approval requires current authenticated approval before delivery. Technical
completion records observed delivery and settled within-budget evidence,
not Goal success; outcome requires separate observation evidence after the
specified window. `execution_succeeded` and `outcome_verified` remain
distinct.

## Checkpoint and lifecycle boundaries

The lifecycle uses exactly the explicit canonical diagram's forward edges
and cancellation from eligible nonterminal states. NEEDS_EVIDENCE,
WAITING_INPUT and BLOCKED have no documented resume edges; they can request
cancellation, but this foundation does not invent arbitrary resets or
resume transitions. An eventual scheduler/replan protocol must define
authenticated recovery edges. A mission cannot revise its approved spec
or replace its warrant in this foundation. New DAG plan versions after
approval require the separate M-02/M-03 replan, permission and budget
reassessment integration.

Checkpoint records pin plan/warrant/policy, base commit, task/step,
workspace/artifact digest and cumulative consumption. Previous artifact
IDs/digests and external operation IDs/correlation digests cannot disappear
or be silently rewritten. Monotonic counters, unique references and
explicit external intent/unknown/observed/reconciled states prevent a
new checkpoint from pretending uncertain effects never occurred.
An overrun checkpoint may record actual consumption, but readiness,
repair or successful delivery cannot use that as approval. Unknown/intended
external effects fence progress/delivery/terminal compensation until
trusted reconciliation. Safe stop, credentials revoked, compensation
plan/completion and budget settlement gates are needed for cancellation.

The persisted checkpoint is a recovery record, not an executable workspace
snapshot or actual external idempotency adapter. Runtime must persist
real ActionIntent before each effect, reconcile external correlation IDs
before retry, never refund an uncertain start, and enforce timeout,
heartbeat, fencing and hard caps continuously. No raw external credentials,
command bodies or provider output in checkpoint records. Artifact and
external correlation IDs are opaque references that the adapter must
resolve in scoped storage. Manual recovery/escalation, run ownership,
backoff, replay after worker kill and actual compensation/revocation are
not implemented. M-09 and M-10 remain partial until those services and
scheduler behavior are exercised against fixtures.

## Verification

From repository root:

```powershell
.venv\Scripts\python.exe -m pytest packages/platform-core/tests/test_mission_lifecycle.py -q
.venv\Scripts\python.exe -m pytest packages/platform-core/tests/test_missions_integration.py -q
```

The second suite uses existing opt-in `AEO_TEST_DATABASE_URL`, exclusively
for a disposable authorized PostgreSQL database migrated through 0011.
It creates isolated random fixtures and cleans only those records. It
covers version/ledger/outbox atomicity, savepoint/outer rollback, CAS
competition and operation replay, durable repair state and checkpoint
reconciliation, scope denial, stale goal safe cancellation, FK and history
update guards. The gate is a synthetic fixture; no real authorization,
verifier, sandbox, agent or external action is performed. An unset URL
skips the PostgreSQL cases, which must pass on a migrated DB before
claiming database integration evidence.

