# Durable governance authority (S-03/S-06/D-01/M-04/G-05)

## Registration and data

Migration `0012_governance_authority` follows `0011_mission_state`. Import
`aeo_platform.authority_models` in Alembic env before using shared
`Base.metadata`. The migration creates security.global_authority,
platform_admins, policy_versions, tenant_authority, authority_controls,
warrants, policy_decisions, approvals and action_permits in the existing
security schema. Only the global fencing row is seeded. There is no default
policy, identity, approval, budget or warrant. PostgreSQL history guards
reject UPDATE of policy versions, warrants and policy decisions. Existing
identity/goal mutation triggers invalidate permits and advance the tenant
epoch; mission-phase changes fence permits belonging to the departed phase.

Deployments must restrict direct DB writes to trusted services and restrict
DELETE/TRUNCATE and administrative changes using database roles. The migration
does not establish a database-role/RLS boundary or retention policy. It does
not provision users, platform admins or credentials.

## Internal API (authenticated human/operator boundary)

The following functions in `aeo_platform.authority` use a caller-owned
AsyncSession transaction. Actor must be constructed from the authenticated
server session, not from request JSON. For mutation endpoints, use the
existing API Idempotency-Key and exact expected-version/digest checks;
commit before returning a result. Do not expose local observer identity
as an authenticated human.

- `publish_policy(session, actor=..., policy=AuthorityPolicy(...),
  expected_version=...)` appends an explicit version and invalidates
  prior authority. Only active tenant members with admin or security_admin
  role may publish. No agent may change its own policy. Initial version
  expects 0; later versions are CAS protected. The policy is a typed
  organization scope plus explicit per-asset scopes, data classes,
  protected paths and optional action approval requirements (one or two
  independent humans). V0 only supports sandbox, read/branch/test/PR
  permissions, R0/R1 and A0/A2 maximum; no staging, merge, prod or destructive
  authority. The goal charter narrows this further.
- `get_authority_status(session, actor=...)` returns current version,
  effective epoch and active global/tenant controls for an authorized admin.
- `activate_control(session, actor=..., control=GovernanceControl(...))`
  supports STOP, FREEZE_WRITE, QUARANTINE and permanent REVOKE. Tenant admin
  or a goal owner acting within their goal scope may set controls; global
  controls require an active authenticated member explicitly present in
  deployment-provisioned security.platform_admins. A tenant administrator
  cannot self-provision global authority through this API. Selectors are
  conjunctive. Control IDs are idempotent and cannot be rebound.
- `clear_control(session, actor=..., control_id=...)` requires admin
  authority, uses a fresh epoch, and cannot clear REVOKE.
- `list_pending_approvals(session, actor=..., limit=100)` returns only
  currently valid requests on assets the active member may approve.
  `decide_approval(session, actor=..., decision_id=...,
  expected_binding_digest=..., approve=True|False)` loads the exact stored
  decision, verifies the binding digest, epoch, warrant, current asset ACL
  and membership, and inserts an immutable logical response. Approval is
  not a bearer credential. Distinct current approvers are required when
  the policy demands dual control. A rejection blocks that logical binding.
  Approval expiry is capped by the warrant and five-minute request window.
  Approvers cannot select their own scope or submit a fabricated binding.

Runtime ACL requires exact principal type/id and explicit permissions:
repo_read/read/observe for read, branch_write for patch, run_tests for test,
create_pr for delivery. Human approvers require active tenant membership
and both read and approve/repo_approve on the asset. The goal owner must
retain active membership and read authority. A human UUID and runtime
principal type are not interchangeable. ACL rows for a runtime principal
must be provisioned by the trusted owner/platform identity/scheduler path;
no runtime principal credential issuance or ACL grant endpoint is included.

## Mission integration

`evaluate_mission_eligibility(session, actor=..., proposed_warrant=...)`
reads the real current owner/goal/asset ACL, health, charter version,
mission spec, explicit policy and controls, calls the existing pure PDP,
and persists the decision. The actor must be the actual goal owner and
the candidate must match the persisted ELIGIBILITY_CHECK mission. The
proposal is not a grant.

`activate_mission_warrant(session, actor=..., proposed_warrant=...)`
returns EligibilityAuthorization(decision, warrant). Use only inside the
mission APPROVED transition resolver's caller transaction: the eligible
candidate is persisted as an ACTIVE warrant, and the mission state machine
must commit that exact active warrant in its own mutation. If the enclosing
mission transition fails, the grant rolls back. A stored grant on its own
does not authorize a tool. V0 grants one warrant per mission; replacing or
expanding it requires a future trusted replan/reissue workflow.

`check_mission_authority(session, actor=..., mission_id=...)` re-evaluates
the pinned active warrant from DB; it is an advisory policy fact for the
trusted mission resolver, not a permit. The resolver must separately check
actor rights for each mission mutation, plan, resource leases, verifier
and evidence. STOP blocks eligibility/new permits; suppressing creation
of harmless PROPOSED records requires the outer API/mission resolver to
honor controls too. This package does not automatically run a transition
or mint tool authority from a mission state.

For provider/runtime admission, call
`aeo_platform.authority_gateway.load_runtime_snapshot(session, actor=...,
mission_id=...)` in a tenant-first transaction. It requires the real active
runtime principal, persisted grant matching mission warrant, valid phase
and current PDP authority. Returns (MissionView, PolicySnapshot) or None;
it does not reserve quota or authorize a provider/tool call. Low-level
`lock_authority`, `active_mission_warrant`, `build_snapshot` and
`database_clock` are available for other trusted transaction adapters.

## Actual tool PEP

Instantiate one store per **trusted logical operation**:

```python
from aeo_platform.authority_gateway import PostgresAuthorizationStore
from aeo_platform.governance import GatewayAuthorizer

store = PostgresAuthorizationStore(
    session_factory,
    authenticated_principal=runtime_principal,
    operation_id=operation_id,
    runtime_facts_resolver=installed_local_adapter,
)
gateway = GatewayAuthorizer(store)
# A trusted PEP constructs ActionRequest from normalized actual args, not
# from arbitrary model-supplied principal/paths/args_digest/authority facts.
result = await gateway.authorize(request)
# If result.permit is absent, do not execute. Wait for actual approval
# or verified evidence as needed.
# Immediately before one actual execution, claim with the same request.
```

The RuntimeFactsResolver is an explicitly installed trusted local adapter
port. It resolves actual normalized args, canonical/no-follow paths, sandbox
attestation, data policy, evidence, resource lease/rate and conservative
integer budget quote. It must be bounded, read-only and fresh, and must not
accept boolean facts from model/client JSON. Missing or inconsistent facts
deny. This module independently resolves persistent identity/charter/ACL/
policy/control/warrant state, actual DB budgets, and exact approval records;
the adapter cannot declare a budget available. RuntimeFacts is not a public
API or a credential. No live connector, broker, provider or shell call is
implemented here.

The authorization store independently re-resolves facts and policy at
authorization commit. In one transaction, it reserves tenant-month,
goal-month and mission quota via the existing ledger, consumes the chosen
one-use approvals, appends the actual decision/audit, and inserts an issued
permit. Missing, blocked or excessive budget caps deny; no self-increase.
Permit expiry is capped by facts, approval and warrant expiry. The operation
UUID is bound to the exact request digest; once a permit has existed for
it no new permit is issued, even after expiry/revocation/settlement.

`gateway.claim_for_execution(request, permit)` repeats actual PEP facts,
exact stored permit binding, approval applicability, authority epoch,
current mission phase, budget hold and scope checks. The permit is consumed
once and the existing budget reservation is started in the same
transaction as durable action intent. A claim replay is false; a forged
permit or digest mismatch is false. CREATE_PR can obtain approval in
READY_TO_DELIVER/WAITING_APPROVAL but cannot mint/claim until DELIVERING
and the current verified artifact digest matches.

Do not execute on an ALLOW decision alone; require a true committed claim.
The actual adapter must immediately execute at most once and continuously
check `store.execution_current(permit)` / cancellation and enforce its
own timeout, local sandbox/credential limits and result reconciliation.
This poll checks the persisted claimed state, epoch, warrant, mission phase
and budget/time fence; false means stop and reconcile, not retry. A claim
and a later revocation cannot eliminate physical effects already begun;
no live process termination or credential broker is provided.

`store.record_outcome(permit, outcome=..., settlement=...,
result_digest=...)` is only for trusted actual observation/reconciliation.
Known terminal outcomes settle actual ledger usage and append an outcome
audit; exact terminal replay does not double-charge. Unknown side effects
retain the started hold and enter cancel_requested. A revoked unstarted
permit leaves its reservation for the bounded existing lease recovery
service rather than incorrectly refunding claimed work. The ledger retains
real overrun accounting and blocks affected budget accounts.

## Atomic fencing and limitations

All governance/claim operations use tenant organization FOR NO KEY UPDATE,
then global authority fence (shared for tenant operations, exclusive for
global changes), then tenant authority row and downstream records. This
serializes competing tenant authorization, approval, budget and revocation
writes. Effective epoch encodes independent global and tenant counters;
global controls invalidate all tenants, local changes fence outstanding
grants only in that tenant. The epoch is an opaque integer, not a UI float.
Direct changes to membership, ACL, asset/goal versions or status and user/
organization active status trigger epoch changes. Local invalidation is
deliberately conservative: it invalidates all outstanding permits in that
tenant even for narrower scoped control; fresh admissions evaluate the
exact scope, preserving otherwise permitted read-only work under FREEZE.
Global changes atomically mark issued permits revoked and claimed permits
cancel_requested. Clearing a control advances the fence, never reuses old
approval/permit bindings. History records and audit provide provenance; an
unknown database/transaction result never grants execution. Under lock
conflicts/deadlocks the database may reject a transaction; gateway denies.

Remaining before production write execution: real runtime authentication/
credential issuance, canonical path/args and attestation adapter, resource
lease/rate integration, actual provider/delivery/tool PEP mounting and
runtime cancellation/compensation/reconciliation, independent verified
evidence, approval UI/owner conflict resolution, operator provisioning and
RBAC/RLS/retention controls. The actual tool adapter must make its safe
start/cancellation boundary explicit; durable action intent is not proof
of a physical side effect. A global stop for proposal creation and persisted
mission cancellation transitions require coordinated outer resolver/runtime
integration. S-03/S-06/D-01/M-04/G-05 are not collectively complete from
this backend alone.

## Verification

Run the pure policy suite plus the opt-in disposable PostgreSQL suite:

```powershell
.venv\Scripts\python.exe -m pytest packages/platform-core/tests/test_governance.py -q
.venv\Scripts\python.exe -m pytest packages/platform-core/tests/test_authority_integration.py -q
```

The DB suite needs `AEO_TEST_DATABASE_URL` pointing to an explicitly authorized
disposable database migrated through 0012; do not use a shared production DB
because the global control test deliberately activates the global fence.
Tests use isolated fixture tenants, real persisted governance/approval/permit
and budget transactions, and synthetic local PEP evidence/non-governance
mission facts. No external tool/provider or credential operation is performed.

# HTTP integration

The API exposes tenant administrative status/policy/control operations at
`GET /v1/governance`, `PUT /v1/governance/policy`,
`POST /v1/governance/controls` and
`POST /v1/governance/controls/{control_id}/clear`.
Only the tenant scope may be activated from the HTTP control endpoint.
Authenticated approvers use `GET /v1/approvals` and
`POST /v1/approvals/{decision_id}/decide` with the persisted binding digest;
`GET /v1/audit` returns administrative metadata, not raw evidence or tool inputs.
Mutation keys are UUIDs; policy updates require the exact quoted version in
`If-Match` (0 for initial publication). Replay rechecks current authority
instead of returning an old permission grant.

The mission owner may submit an explicit proposed warrant to
`POST /v1/missions/{id}/authorize` with the current mission revision and
an idempotency key. The actual PDP decision and eligibility transition commit
atomically; APPROVED is not permission to start a tool. A cancellation request
at `POST /v1/missions/{id}/cancel` atomically appends the lifecycle event and
a permanent mission-scoped REVOKE. A live owner can stop their own mission
even after asset read access is revoked; the response is minimal metadata.
CANCEL_REQUESTED is not proof of a stopped process or successful compensation.
These require independently verified runtime reconciliation.

Verification: 10 PostgreSQL authority integration tests and the expanded
mission HTTP integration test passed against a disposable migrated PostgreSQL
instance. The HTTP test uses a controlled identity dependency, not a live
identity provider. It exercises admin denial, policy CAS/replay, actual
eligibility and cancellation after asset ACL removal. No external tool was run.
