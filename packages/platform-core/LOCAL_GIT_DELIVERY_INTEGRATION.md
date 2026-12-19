# Local verified Git publication and PR admission

This is an installed service slice for an isolated synthetic repository. It does
not add a production Git push tool, credential, remote URL, API or worker
registration. No migration is required (uses the existing mission, authority,
budget, artifact, resource lease, PR intent and audit records).

This document describes the disposable Git adapter only. The opt-in worker
uses `PublishedRepository` instead and cannot call the fixture publication
path. See `docs/runbooks/MISSION_RUNTIME.md` for the external prerequisites.

## Interface

`aeo_platform.local_verified_delivery.LocalVerifiedDelivery.prepare(...)` takes
the installed WorkspaceCustody, authenticated coordinator, exact RuntimeBinding,
current owner-approved ProtectedTestRegistry, installed verifier and runner
identities, and the read-only pinned GitSnapshotLoader. The mission must be
READY_TO_DELIVER on an active fenced allocation. Its registered repository must
explicitly have metadata `local_pr_fixture: true`, provider `github`, and a
canonical synthetic `fixture/<name>` repository slug. No actual GitHub numeric
repository ID or credential is selected: the adapter creates its own private
bare repository and synthetic repository ID.

The loader reopens the three durable objects from the sealed checkpoint,
checks exact tenant/object keys, classification, sizes, SHA-256 bytes, original
seal/verification checkpoint/READY event chain, live mission and warrant,
current protected test pins and independent service identities. It reparses
the baseline and candidate report bytes, checks receipts and case counts
against the current registry and requires the verifier's actual settled budget
record. It uses the same `_current`, `_scope`, `_required` and verification
gate as the installed preparation/verification path. No submitted model
success/approval/commit fields are used. The source mirror's actual base
object and tree must match the sealed canonical baseline.

The derived canonical Git head contains regular non-executable text blobs,
the exact verified candidate tree, the exact base parent and deterministic
author/time/message; the message binds a provenance digest of mission, plan,
baseline, candidate and verifier evidence. A candidate with no changed files
is rejected. The resulting `runtime.pins` and `runtime.request` bind
`CREATE_PR` to the derived artifact, branch/base/head and canonical changed
paths. `runtime.authorizer()` is the existing PostgreSQL authorization
gateway with this installed resolver and fence. It requires the explicit
CREATE_PR approval policy, revalidates actual evidence on evaluate/authorize/
claim, and reserves a conservative two logical delivery operations
(local ref materialization and PR) plus 30 seconds using the real budget
gateway. The two logical units are not individual Git subprocesses or HTTP
requests. No quote is accepted from the model.

Call `runtime.wait_for_approval()` directly from READY_TO_DELIVER. It checks
live authority, independent artifact bytes, the current lease and absence of
unreconciled effects. The review request and WAITING_APPROVAL event commit
together or both roll back. New requests expire after five minutes or at the
earliest mission, warrant or lease hard deadline, whichever comes first.
An existing exact request keeps its original deadline; retries after
transition cannot add another request. The local
authorizer cannot enqueue reviews separately. Following the required
independent approvals, `runtime.enter_delivering()` reevaluates the same action
under the tenant lock and atomically reserves the real two-operation budget
alongside the DELIVERING transition and its decision/event. A lifecycle denial
rolls back any new reservation. The local authorizer reuses only that exact
unclaimed reservation (same request digest, amount, month, expiry and locked
accounts); all other authority, approval, permit and claim checks remain in the
existing gateway. It cannot mint a permit before DELIVERING. The fixture may install
`runtime` as both `runtime_resolver` and `execution_fence` on
`PRDeliveryService`. A controlled test-only PRRemote preflight invokes
`runtime.publish_for_claimed_intent()` **after** the service durably creates
its PREPARED intent and claims the actual permit. That method verifies the
exact claimed permit, consumed unexpired approval(s), actual started budget,
live lease, epoch and pinned mission before recording a deterministic
`delivery.local_git.started` audit event. After committing intent it rechecks
authority and holds that lock during the bounded local Git transaction.
Reconciliation reads the actual ref and Git objects and appends one
`delivery.local_git.observed` audit event. The fence requires the observed
branch still matches the verified head and base immediately before PR dispatch.
The existing PR service's POST boundary and response-loss reconciliation
remain unchanged. Keep the heartbeat/lease active while running delivery.

After the durable PR intent is OBSERVED, `runtime.settle_observed()` rechecks
the exact claimed permit, its budget, matching Git intent/observation audit,
actual Git objects and refs, and unique matching PR observation audit. It
settles the same hold through the existing gateway with two logical operations,
zero fixture monetary cost and elapsed seconds rounded up from the start of the
hold to the durable observation time (including delayed reconciliation). The
evidence digest binds both observations and the permit/reservation. Replay while
the lease and mission remain current uses the same settlement and cannot charge
again. An uncertain, prepared, dispatching or blocked PR never grants settlement;
overruns are accounted but cannot advance to successful completion.

`runtime.complete_observed()` requires all mission holds settled/released and
permits settled/revoked, plus the same durable observations and exact delivered
artifact. For a fixture mission without an outcome measurement it records
COMPLETED_WITHOUT_OUTCOME and requests resource lease reconciliation in the same
transaction. Capacity is retained pending independent shutdown proof. A mission
with an outcome measurement needs a separate outcome scheduler; no outcome or
Goal success is inferred from a PR observation. These operations are fixture
specific, require the current active lease and authority, and do not attempt to
recover a process-local bare repository after process loss.

## Local atomicity and recovery

`DisposableGitRemote.create` constructs a new private bare repository,
without writing to or fetching from the user's source repository. It imports
only the exact baseline objects, marks the base shallow if it has history,
and provisions the base ref in this disposable fixture. It uses bounded
canonical Git object encoding and native Git `update-ref --stdin` with
`verify refs/heads/<base> <base_sha>` and
`create refs/heads/<mission> <head_sha>` in the same transaction. Both ref
conditions are atomic in this local Git implementation; neither ref is
overwritten. Unreachable objects may remain after a failed CAS, confined to
the private repo. No hooks, worktree filters, inherited Git configuration,
network or arbitrary destination are used. Config and local path identities
are checked, and the adapter owns cleanup.

If a response or process step is lost after Git intent, do not issue another
CAS. Re-observe exact base and branch, commit bytes, and reconstructed candidate
digest. An existing intent with an absent/mismatched branch is unresolved.
The audit pins identify the local repository instance; a new arbitrary local
repository cannot be substituted. The disposable repository is process-local:
there is no process-crash persistence/reopen service, and cleanup after tests
is intentional. If authority is revoked, require operator reconciliation;
no automatic compensation/deletion/retry is implemented.

This local atomic ref transaction is **not** proof that real external GitHub
push provides an atomic base comparison. A normal remote `git push
--force-with-lease` can CAS the head ref; checking an unchanged base before
push is not an atomic compare of that base. Production needs a distinct
explicitly authorized Git publication action, scoped credentials, repository
ownership/branch fencing and a server-side atomic compare or safe failure
reconciliation. CREATE_PR does not imply real remote ref write authority.
The fixture bridge is in the integration test only. There is no production
transport. The local fixture has a lifecycle gate and observed settlement; a
production publication boundary, safe stop/release of unused reservations after
interruption, outcome scheduling and post-revocation/crash recovery remain
separate work. Unresolved delivery budget stays held.

## Verification

Run the pure Git tests with no DB or external credentials:
`python -m pytest packages/platform-core/tests/test_local_git_delivery.py -q`.

The opt-in test
`packages/platform-core/tests/test_local_verified_delivery_integration.py`
is intended for a separately approved disposable PostgreSQL/S3/Docker fixture
with the PR migration installed and `AEO_TEST_LOCAL_PR_DELIVERY=1`. It uses
actual local executor, native runtime, budget and permit ledger, artifact
custody, independent Docker oracle, Git and MockTransport HTTP. The updated
test exercises the actual delivery gate, exact pre-held quota at zero spare
request capacity, withheld PR observation, settlement replay and lease
reconciliation request. It changes only its own test fixture data, restores a
temporarily swapped artifact, and cleans up its isolated bare repository.
The HTTP fixture reads real local Git refs and commits its in-memory PR before
dropping the POST response.

Historical verification on 2026-11-27 before the lifecycle/settlement changes:
all five tests passed (four native Git tests and
one opt-in PostgreSQL/S3/Docker/Git/MockTransport integration) in 47.09s
against the previously authorized disposable fixture database with migration
0017 installed. The run emitted 165 non-failing SQLAlchemy DISTINCT ON
deprecation warnings. The synthetic DELIVERING gate, controlled remote PR
and unresolved delivery hold remain explicit limitations. This does not
verify the amended migration 0018 or live external delivery.

The 12 focused denial tests in `test_local_delivery_lifecycle.py` passed
without database credentials. The updated end-to-end lifecycle test also
passed with the explicit disposable fixture opt-in as part of the 19-test
mission/delivery regression (309.74s, no skips/failures, 1,673 SQLAlchemy
warnings). This verifies the new local lifecycle path, including withheld
PR observation, exact pre-reserved quota, idempotent observed settlement
and lease reconciliation request, not production publication.

## Human review of the exact verified candidate

The authenticated governance API exposes a read-only
`GET /v1/approvals/{decision_id}/review` for an eligible pending CREATE_PR
decision. The service checks current tenant membership, read and approval
authority, active warrant, policy/plan/epoch bindings and the immutable
checkpoint/verification chain. It reopens bounded baseline, candidate and
verification report objects using derived tenant-scoped keys, verifies their
bytes and metadata, reconciles the stored independent test reports, and
derives the candidate Git head. Only the complete bounded text diff and
reconciled test counts are presented; hidden test bodies, raw reports and
storage keys are not returned. Unsupported text, invisible controls,
redaction-sensitive content and oversized diffs fail closed, rather than
presenting a partial review.

The browser loads this evidence through an authenticated no-store route and
requires the exact binding digest for positive confirmation. A positive
CREATE_PR approval through the HTTP API also requires the reviewer-bound
review digest. The API reopens the evidence and checks that digest before
recording the decision. Rejecting an action does not require a successful
review. Non-PR approvals retain their existing behavior. The lower-level
trusted governance service remains a separate exact-binding approval boundary.

The extended PostgreSQL/S3/Docker/Git/controlled-HTTP integration passed in
36.33s after fixing fixture-only idempotency cleanup. It checks unauthenticated
and foreign tenant denial, absence of raw storage material, missing review
digest, artifact byte swap denial, exact replay, and distinct reviewers'
review digests before the existing controlled PR recovery path. Seven
additional review presentation tests pass. The frontend typecheck, lint,
production build and all 19 proxy tests pass.

This does not prove that a human actually read the diff, independently rerun
the oracle at approval time, or inspected every aspect of the action request.
It does not add authority to publish remotely, expand the supported Git
workspace format, or close the production delivery and settlement gaps.
