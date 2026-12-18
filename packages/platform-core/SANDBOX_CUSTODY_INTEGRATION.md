# Local sandbox custody and recovery

This bounded slice adds a host-local durable operation journal and exact
container recovery to the existing DockerSandbox. It addresses missing
sandbox identities after worker loss (M01 / M-09). It does not resume agent
reasoning, replay tools, reconcile PRs (M-08), or release a resource lease.

## Installation boundary

Module: `aeo_platform.sandbox_custody`. The existing installed local mission
worker now uses custody for preparation, public smoke tests and independent
verification. No shared API, migrations or database schema were changed.

Provision a private, persistent, operator-controlled local journal directory
on the sandbox host, inaccessible to model execution and containers. On POSIX
the code requires current ownership and private directory modes; on Windows
the installer must enforce the equivalent ACL. Do not pass a path, binding,
principal, Docker endpoint, or profile from an API/model. Never replace,
reset, or delete a journal to unblock work. Keep the same local root across
worker/recovery restarts. The journal is not a hostile-host tamper-proof
store; normal host privilege and Docker daemon isolation remain requirements.

The protected MissionWorkerManifest now requires `sandbox_journal_root`
and a distinct `tool_runner_id`. Existing installations must explicitly
configure them; a missing, relative, aliased or inaccessible root fails
composition. It cannot overlap the Git mirror or protected secrets mount.
The starter pins its root directory identity for the lifetime of the
installation. It binds a fresh `DockerCLIExecutor` for preparation
(coordinator, PLANNING), the optional registered public smoke tools
(tool runner, EXECUTING), and protected verification (runner, VERIFYING).
The verifier identity is distinct from all three and the agent principal.
The installed template itself refuses unbound execution. The optional
`public_cases` manifest entries expose only registered smoke cases with
unique command references distinct from hidden acceptance registrations.

`DockerCLIExecutor.bind_custody(...)` constructs a
`SandboxJournal(root, binding, executor)` and
`PostgresSandboxAdmission(sessions, binding, executor, coordinator, phase)`
using the exact allocated RuntimeBinding and installed service identity.
It injects them into `CustodiedDockerSandbox` while preserving the immutable
profile and runner version. The actual live lease and exact phase are
checked before create/start and before accepting results. The existing
preparation, tool and verification services still own the action-specific
authorization and budget hold, and their current callback is mandatory
and rechecked inside the custodied create/start boundary. A leased public
tool or local mission verifier rejects an unbound/mismatched runner. No
permit or reservation is minted by the custody guard. The standalone
low-level DockerCLIExecutor fixture remains available for isolated tests.

Each scope is the exact binding plus executor. The complete installation must
inventory all scopes for its allocated run; an empty individual scope is not
evidence that no other worker/sandbox ran. This slice allows at most 512
sequential operation records per scope and no subsequent create while any
prior record is unresolved. An exclusive next numbered directory makes
concurrent creates fail closed, even with different operation UUIDs. There is
no automatic journal reclamation. Use a trusted local filesystem, not a
network or container-writable mount.

## Intent and observation

Before create, the journal persists a unique operation UUID, canonical
binding and service identity, profile/input digests, immutable image ID,
local daemon identity digest and creation time. The container name is derived
from the UUID; its labels bind the exact intent digest and tenant/mission/
lease/fence. Existing Docker isolation limits and fixed approved profile are
retained. No raw input, output, image environment, credential, or arbitrary
Docker inspect configuration is persisted.

After create the returned full 64-hex container ID must match an independent
daemon inspection of the exact labels, name, image and created state. The
journal pins that ID. The start-request record is durable before start and
records intent, not proof that the process started. After a bounded attach,
the actual daemon must report exited, no running/paused/restarting process,
PID zero, matching exit code and no OOM before output may be accepted. The
journal stores an output digest, not the output bytes.

Events are append-only canonical JSON with hash-chain checks and exclusive
file creation, fsync of contents, and POSIX directory fsync. A partial or
unexpected record fails closed; no record is silently overwritten or skipped.
On Windows file fsync covers the process-loss case, but directory entry
durability under abrupt host power loss is not guaranteed by this stdlib
implementation. Hash chains detect inconsistent records, not a privileged
host deliberately rewriting the entire journal.

Normal cleanup is bounded and targets only the exact independently matched
full container ID, never a name-only removal, shared cleanup or prune. An
ambiguous create may be resolved by finding the exact unique name and
matching all identity labels; missing name remains unknown. After an
ambiguous remove response the code reads the actual daemon again; only a
successful bounded list on the same daemon showing that exact pinned ID
absent is recorded as removal observed. Daemon replacement/reset, mismatched
labels/identity, unavailable Docker state and malformed journal are errors.
The local daemon must remain under trusted operator custody; Docker CLI does
not provide an atomic transaction binding daemon identity across separate
commands. A different daemon identity is never silently accepted.

## Recovery interface

Open the same journal root with the original binding/executor. Construct
`SandboxRecovery(installed_sandbox, journal)`. Its
`observe(operation_id)` performs bounded read-only daemon queries, returning
a typed DockerObservation for that operation:

- PRESENT: exact identity and current container state observed.
- UNKNOWN_CREATE: no matching name before a container ID was pinned. A
  delayed create might still happen; no physical stop proof is available.
- IDENTIFIED_ABSENT: a pinned exact ID is absent from a successful same-daemon
  list. This is a limited container observation, not worker death proof.

An independent scheduler/admin can call
`remove_after_lease_reconciliation(session, actor=..., operation_id=...)`
only in a caller-owned transaction after the actual resource lease entered
RECONCILIATION_REQUIRED. The code uses the existing get_resource_lease
authorization and locks, checks exact lease, tenant, principal, plan, fence,
asset, goal and epoch, and rejects the original executor/runtime principal.
If create response was lost, recovery first re-observes and pins the exact
owned full ID before removal. If the ID cannot be established, it does not
send a removal. An already observed removal is read again, never blindly
repeated. A restored/reappearing exact ID after recorded removal is an error.

The recovery service does **not** produce ReconciliationProof or set any of
worker_stopped, credentials_revoked, external_effects_reconciled. It does not
settle reservations, cancel permits, release resource leases, resume an
interrupted mission, reissue a start/create, or operate on unrelated
containers. Existing portfolio reconciliation must keep capacity occupied
until independently supported full proof and all durable effects/holds are
resolved. A container absence does not imply a provider request stopped or
an external PR was reconciled. An unpinned missing container remains open for
operator investigation.

## Validation

`python -m pytest packages/platform-core/tests/test_sandbox_custody.py -q`

Tests use real temporary local journal files, a controlled Docker command/
state fixture, and explicitly synthetic admission/lease lookup. Two crash
tests spawn and terminate only their own benign child worker after create
or start, with controlled daemon state persisted independently in a file.
A new observer reopens the journal, observes the exact identity and performs
the guarded exact-ID removal against that fixture. Other tests exercise
response loss, unknown absence, concurrency, cancellation, wrong labels,
revoked admission, daemon change, corrupt records and incomplete journal slots.
The initial worker-only run used no live Docker daemon, user container,
production credential, PostgreSQL database or migration.

The supervised native mission integration fixture now runs preparation,
a permitted public smoke test and four independent baseline/candidate
cases using the three separate custody scopes; it checks the actual
permit and budget settlements and full journal event chains. The opt-in
real benign Docker test also checks actual container exit/removal
observations. These real Docker/PostgreSQL/S3 tests require the existing
explicit authorized fixture settings; they were skipped when those
settings were absent. A subsequent opt-in run against the existing isolated
Git/PostgreSQL/S3/Docker fixtures initially failed eight cases because the
Go inspect template passed an unparenthesized index expression to json.
The corrected template and bounded error propagation passed all 13 custody
tests, including a real benign container. The combined custody, local
executor, workspace, local verified delivery and installation regression
then passed 34 tests, no skips or failures, in 217.62 seconds. No new
database/migration or Docker daemon was provisioned. Production independent
reaper acceptance and arbitrary-step resumption remain unverified.
A production installation needs independent
worker supervision, durable complete host inventory, scoped credential
revocation evidence, external reconciliation and accounting settlement,
cross-host placement, TTL/recovery dispatch and separately tested checkpoint
resumption. Do not claim M01/M-08/M-09 complete from these tests.
