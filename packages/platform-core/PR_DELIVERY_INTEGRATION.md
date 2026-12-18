# Durable draft PR delivery slice (M02)

Internal service, disabled by default: no API endpoint, worker wiring, credentials,
or external request is installed. The existing GitHub observation client remains read-only.

## Contracts and entry point

- `aeo_contracts.pr_delivery.PRDeliveryPins` includes one runtime-allocated
  operation UUID, tenant, mission, plan, exact asset and artifact digest, GitHub
  repository slug and immutable numeric repository ID, base branch/commit,
  dedicated head branch and expected commit. Its canonical digest is the actual
  CREATE_PR action argument digest. The deterministic draft body is a marker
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
- `aeo_github.pr_delivery.GitHubPRDelivery` is a separate adapter with required
  explicit transport injection. It checks the repository ID, exact remote base
  and head refs/commits, and a bounded list of all PRs for the mission branch.
  It sends one POST for a draft PR. No redirects, arbitrary API URL, inherited
  proxy environment, automatic retry loop or reuse of observer credentials.
  Installation must supply a tenant/asset-bound transport with retries disabled.

## Recovery states

| State | Interpretation and action |
|---|---|
| prepared | Immutable intent exists. Only an actual fresh successful permit claim may proceed. If the process died after claiming, this state cannot be replayed into dispatch with the consumed permit; operator investigation is required. |
| blocked | A definite local pre-dispatch stop (e.g., pin mismatch or lost authority); no POST. Operator reviews, never reuses the operation. |
| dispatching | Durable one-shot boundary committed; even a crash before transmitting is treated as ambiguous. Never dispatch again. |
| uncertain | GET did not establish the external result, including absence, ambiguity, timeout or changed refs. Continue bounded read-only reconciliation or escalate. |
| observed | Exactly one PR on that branch was independently read from the repository with the expected marker, repo ID, refs and SHAs. Number and canonical observation digest are immutable. |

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

Remaining production work: a trusted integration must derive the head commit
from the sealed, verified workspace, prove the exact changed paths and commit
provenance, publish it under a separately authorized fenced Git operation,
provide a lease/fence and scoped non-retrying GitHub credential transport,
and enforce branch ownership/immutability across missions and tenants.
GitHub's branch-based create endpoint cannot atomically compare the head SHA;
a ref move between preflight and creation can cause an external PR whose
pins do not match. The reconciliation path refuses to claim that as verified
delivery. External reconciliation evidence is intentionally separate from
mission lifecycle transition, accounting settlement and outcome observation:
these must be wired to trusted services and must preserve uncertainty. Started
budget reservations remain held; this slice does not settle or release them.
No public/model-facing endpoint or production delivery claim is made.
