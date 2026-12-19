# Durable draft PR delivery slice (M02)

Internal service, disabled by default. An installed mission worker can opt in
for an already published head or a separately authorized create-only branch
and draft (see `docs/runbooks/MISSION_RUNTIME.md`). The
existing GitHub observation client remains read-only.

## Contracts and entry point

- `aeo_contracts.pr_delivery.PRDeliveryPins` includes one runtime-allocated
  operation UUID, tenant, mission, plan, exact asset and artifact digest, GitHub
  repository slug and immutable numeric repository ID, base branch/commit,
  dedicated head branch and expected commit. Its canonical digest is the actual
  draft action argument digest. The deterministic draft body is a marker
  derived from the operation UUID and the full pin digest; callers cannot
  choose arbitrary payloads.
- `aeo_platform.pr_delivery.PRDeliveryService` uses an authenticated principal,
  an installed trusted runtime resolver and tenant-scoped remote adapter. Use
  the existing governance authorizer to acquire the exact permit first (human
  approval where policy requires it), then pass the typed request and permit to
  `dispatch(pins, request, permit)`. The service revalidates persisted permit,
  mission state DELIVERING, warrant, artifact and asset mapping; it claims the
  actual PostgreSQL permit and budget exactly once. The final local boundary
  rechecks authority epoch, time, budget hold and the supplied execution fence.
- `aeo_github.pr_delivery.GitHubPRDelivery.installed` binds a separate token to
  the fixed GitHub transport. It checks the repository ID, exact remote base
  and head refs/commits, and a bounded list of all PRs for the mission branch.
  It sends one POST for a draft PR. No redirects, arbitrary API URL, inherited
  proxy environment, automatic retry loop or reuse of observer credentials.
  Tests inject a controlled transport and do not contact GitHub.

## Recovery states

| State | Interpretation and action |
|---|---|
| prepared | Immutable intent exists. Only an actual fresh successful permit claim may proceed. If the process died after claiming, this state cannot be replayed into dispatch with the consumed permit; operator investigation is required. |
| blocked | No PR POST. A branch push may have succeeded. Check publication audits and remote state; never reuse the operation. |
| dispatching | Durable one-shot boundary committed; even a crash before transmitting is treated as ambiguous. Never dispatch again. |
| uncertain | GET did not establish the external result, including absence, ambiguity, timeout or changed refs. Continue bounded read-only reconciliation or escalate. |
| observed | Exactly one open draft was independently read with the expected marker, repo ID, refs and SHAs. Both live refs matched again. Number and canonical observation digest are immutable. |

Use `reconcile(operation_id)` from the original authenticated principal with
current repository read rights and the exact adapter pins. This performs GET
only. No new write permit, retry, state rewind, replacement UUID or replan is
allowed to bypass an existing mission intent. The DB enforces one intent per
mission and permitted transitions, and records state changes in the audit log.
An HTTP 201 is not itself accepted as evidence. A missing PR is not evidence
that the write did not occur. No autonomous compensation, closing, or deletion.

## Validation and boundaries

Migration: `0017_pr_delivery` down `0016_capability_registry`. Only on an
explicitly disposable migrated PostgreSQL database, set
`AEO_TEST_DATABASE_URL` to its fixture connection and run
`python -m pytest packages/platform-core/tests/test_pr_delivery_integration.py -q`.
The existing authority harness supplies synthetic mission/workspace verification
facts; actual authority/approval, permit/budget claim, durable PostgreSQL
transitions and HTTP request/response handling are exercised. The MockTransport
fixture commits PR state then raises a read timeout, temporarily hides the PR,
and recovers with a new service and client. No live external connections or
credentials are used.

The installed worker derives the head from the sealed verified workspace,
waits for reviewed approvals under the live lease, and settles observed work
through `LocalVerifiedDelivery`. In `PUBLISH_DRAFT` mode a separate credential
can create `aeo/<mission UUID>` over fixed GitHub HTTPS. The empty expected
value in `--force-with-lease=<ref>:` means **absent only**, not permission
to replace a ref. The worker commits a one-shot `delivery.github_branch.started`
audit before push; a new-ref result plus matching remote reads are required for
`delivery.github_branch.observed`. Both records are required for PR dispatch
and settlement. A `prepared` intent with only a started audit is ambiguous;
inspect GitHub without writing. PR reconciliation does not retry or compensate
for branch publication. Synthetic Git pushes and controlled API tests are not
live GitHub validation. Enforce exclusive branch ownership on the repository.
GitHub's branch-based create endpoint cannot atomically compare the head SHA;
a ref move between preflight and creation can cause an external PR whose
pins do not match. The reconciliation path refuses to claim that as verified
delivery. Unconfirmed writes retain their holds. Read-only recovery alone
does not complete the mission or release capacity. No public/model-facing
write endpoint or live deployment is implied.
