# Native step-boundary custody (M01 foundation)

The installed local mission executor writes a protected, versioned boundary
artifact before the first provider operation, after a successful provider
response proposing an available and schema-valid tool, after a completed tool,
and before handing a successful candidate to final workspace custody.
The optional sink on the lower-level NativeRuntime is mandatory in the
installed LocalMissionExecutor composition. It is not an agent tool or public
API. No new database migration is needed.

Each boundary is pinned to the run, tenant, mission, goal, asset, plan, warrant,
provider/grant and original live lease/fence. The private S3 object contains
the screened native calls and results, a pending call if appropriate, exact
request/step cursors, baseline/candidate digests, canonical candidate bytes,
executed permit IDs and original task/system/schema digests. The task text,
raw model response, credential, and final candidate message are not retained
in this object. The candidate message contributes only its digest.
Unvalidated proposals are audited as denials without storing their arguments.
A schema-valid pending call is still untrusted and has no execution authority.

The writer checks the actual preparation/runtime budget and permit records,
provider and tool receipts (including reconstructed provider request bytes,
completion/result digests and operation IDs), exact workspace lineage and
current authority. An upload reservation is acquired before S3 publication.
The bytes are read back and the same evidence is rechecked before atomically
committing metadata and a digest-only audit barrier in PostgreSQL. Any failure
stops the bounded runtime; it does not authorize an automatic retry.
Each record links to the preceding artifact digest and is deterministically
identified by run ID and step. The native step cursor excludes the one
preparation step in this installed composition.

The private loader requires the original live EXECUTING lease and authority,
original task, registry, and pinned baseline. It checks the contiguous
metadata/barrier chain, reads and verifies the latest object's canonical
bytes, and reconciles the complete transcript against actual operation
receipts. A missing or unmatched later receipt, unresolved hold or permit,
foreign binding, or corrupt latest object denies reload. It returns evidence,
not a mutable workspace, action permit, or replacement lease. Historical
object bytes are not reread on every reload; the latest artifact contains the
complete bounded transcript. The existing final sealed/verified checkpoint
still contains exactly the baseline, candidate and verification report.

## Limits and outstanding work

Boundaries are limited to 129 records, 512 KiB serialized transcript per
record, the existing canonical snapshot size cap, and 64 MiB aggregate
committed boundary object bytes per run. Repeated snapshots and readback
increase storage and latency, which count toward the real mission deadline.
Failure to persist is fail-closed. The existing upload-reservation cleanup
handles uncommitted uploads; no new purge or retention policy is installed.
Deployments must protect the artifact store and metadata with appropriate
access controls, encryption and retention; this change does not establish
production RLS, immutability, secret detection completeness or deletion.
The existing egress checks and exact credential screening are retained.

This is not M01 exact-step process restart. There is no replacement-executor
generation, independently observed child termination, lease takeover,
transcript continuation, or re-dispatch path. Provider settlement and the
boundary barrier are separate transactions; a crash between them is a gap,
not replay permission. Reusing an expired lease or resetting BLOCKED to
EXECUTING is prohibited. A future continuation must establish quiescent
effects and fresh authority before using these records, and must pass the
actual step-7 kill/restart acceptance case. No unknown external effect can be
replayed simply because its cost has been charged.

## Verification

Focused runtime tests cover exact cursors, completion pins, duplicate and
invalid records, storage failure before subsequent effects, unvalidated
proposal denial and literal credential screening. The opt-in real
PostgreSQL/S3/Git/Docker installed-executor test checks reload through a fresh
in-memory workspace after a patch, tampered object and wrong-run rejection,
refusal during a subsequent started provider operation, and the unchanged
final independent-verification path. Provider HTTP is controlled transport.
These are not physical process-restart or live-provider acceptance.

The seven focused boundary tests and 54 native runtime tests passed as
part of a 73-test focused regression. The four installed executor cases,
including the fresh-workspace reload/tamper/in-flight suffix checks,
passed as part of the 19-test combined mission/delivery regression
(309.74 seconds, no failures or skips, 1,673 SQLAlchemy warnings).
