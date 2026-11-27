# Budget ledger integration (D-04 / S-05 / acceptance D02)

This change implements durable, transaction-scoped budget accounting. It does
not implement the complete portfolio scheduler or enable live tools.

## Migration and model registration

- Revision `0009_budget_ledger` depends on `0008_oidc_identity`.
- Import `aeo_platform.budget_models` alongside the other domain model modules
  in `infra/migrations/env.py` before Alembic accesses `Base.metadata`. This is
  necessary for autogenerate/check to recognize both managed tables. The
  runtime service imports these models itself. No package export is required.
- On a disposable PostgreSQL database, migrate through revision 0009 (or head
  after coordinated later migrations). The project uses PostgreSQL 17;
  this migration requires PostgreSQL 15+ for `UNIQUE NULLS NOT DISTINCT`.
- Tables: `portfolio.budget_accounts`, `portfolio.budget_reservations`.
  Downgrade drops the ledger and its balances; never use it as a budget reset.

## Contracts and API

Import typed inputs from `aeo_contracts.budgets`; functions and errors are
in `aeo_platform.budgets`. Every mutation takes an existing
`AsyncSession` inside the caller's transaction. Commit before using a newly
reserved or newly claimed result. A returned value before commit is not
authorization. Roll back failed/uncertain transactions; reconcile by the
original operation ID before considering a retry.

Provision from authenticated owner/platform policy, never from agent input:

- `provision_budget_account(session, AccountSpec(...)) -> UUID`: immutable
  limits and natural scope. Exact replay returns the account; different
  limits/goal/version at the same key are rejected.
- For each action there must be three accounts: tenant UTC month
  (`scope=tenant_month`, `scope_id=tenant_id`, no goal/version), goal UTC
  month (`scope=goal_month`, `scope_id=goal_id`, current goal version), and
  mission lifetime (`scope=mission`, `scope_id=mission_id`, goal/version,
  no month). Monthly periods are the first UTC calendar day. There is no
  implicit provisioning or replenishment.
- `BudgetUnits` uses integer micro-USD (USD × 1,000,000), requests, steps
  and elapsed seconds. Convert trusted monetary caps conservatively
  (floor limits, ceil reservation/charged cost); never treat a floating
  estimate as measured billing. Each unit is bounded to 10^15. All four
  caps are explicit and every reservation needs positive requests, steps
  and seconds even when money is unknown or zero.

The lifecycle:

1. `reserve_budget(session, ReservationRequest(...)) -> ReservationView`.
   The request contains tenant, goal/version, mission, unique operation ID,
   normalized actual action digest, four-dimensional upper bound and a
   1–300 second lease. It finds current accounts from DB time, verifies
   current goal version and atomically holds all units across all scopes.
   The unique tenant/operation ID and canonical request digest give
   idempotency: exact replay returns the existing state, including terminal
   states, and changed requests conflict. A replay is not a new grant.
2. `claim_budget(session, tenant_id=..., reservation_id=..., claim_id=...,
   action_digest=...) -> ClaimResult`. Check the current goal/version,
   scope block flags, exact digest and unexpired lease; mark started once.
   Use a trusted claim ID and only proceed for `newly_started=True` after
   commit. Persist the same claim ID with the action intent; retry/replay
   returns false rather than permission to execute again. The reservation
   lease is a deadline to start, not permission to run indefinitely.
3. `release_budget(session, tenant_id=..., reservation_id=...,
   reason=ReleaseReason.CANCELLED_BEFORE_START) -> ReservationView`.
   Cancels only a never-started hold. A release reason of `LEASE_EXPIRED`
   requires the DB clock to have reached expiry. Same release replays are
   idempotent; conflicting reason/state is rejected.
4. `settle_budget(session, tenant_id=..., reservation_id=..., claim_id=...,
   settlement=BudgetSettlement(...)) -> ReservationView`. Charge actual
   consumption across all scopes, return unused hold, and retain the
   immutable input/claim and evidence digest. Same settlement replays
   idempotently, mismatches conflict. An unmeasured monetary charge cannot
   be less than the held money; use a conservative charge and mark
   `cost_measured=False`. At least one request/step is consumed for a
   claimed attempt. If actual exceeds any held amount, record the actual,
   set `overrun`, and block every affected account. Do not hide actual
   consumption or release a started but uncertain operation.
5. `recover_expired_reservations(session, tenant_id=..., limit=100)`
   returns IDs of a bounded batch of expired *unstarted* holds released
   transactionally. Started holds are deliberately not reclaimed by time
   alone; reconcile actual outcome/usage with the claim and settle. A
   recovery loop must enumerate tenants through trusted scheduling policy.
   `get_budget_reservation(...)` is a tenant-scoped lookup for reconciliation.

All functions raise `BudgetError` with fixed machine-readable reason codes
for denied transitions; database errors are propagated and must deny
execution. Quota denials do not create a reservation; the caller records
those decisions in its policy/audit ledger.

## Concurrency and invariants

The implementation locks the tenant organization row using PostgreSQL
`FOR NO KEY UPDATE` before mutating any budget state. It also locks the
goal version and budget/reservation rows. This deliberately serializes
quota accounting for a tenant (including across missions) and allows
concurrent tenants. Foreign keys and unique natural scope keys prevent
cross-tenant account references and duplicate mission-lifetime accounts.
Database constraints enforce nonnegative quantities, bounded holds,
valid state/timestamps, and spent + reserved <= limit for nonblocked
accounts. All legitimate mutations must use these service functions and
follow the same tenant-first locking order. Outer gateway transactions
must acquire compatible locks in that order. Deadlock/serialization errors
are fail-closed; retry only a transaction that has not authorized execution.

Existing goal/mission account keys pin the approved charter version.
A revised goal cannot open a fresh account for the same month or mission
and erase consumption. New reservations/claims fail closed until a trusted
version-rebase/cap-adjustment workflow is implemented; reconciliation of
existing holds can continue. Monthly accounting is attributed at reservation
and claim, and pending reservations expire no later than the next UTC
month. An action claimed in one month settles against those original
accounts even after rollover.

Overruns are deliberately recorded even if they exceed a budget: a ledger
cannot undo a provider bill or execution already incurred. Blocked accounts
deny new reservations and claims; started work remains settleable and
unstarted holds remain releasable. The blocked flag is not a global incident
freeze: later monthly periods require a separate operator incident policy.
No administrative reset, unblock, quota increase, cap rebasing, or
correction API is provided.

## Integration still required before enabling writes

- Enforce authenticated tenant/goal/mission identity and active warrant,
  owner-approved cap provisioning and current policy; the service is an
  internal primitive. Mission IDs are scoped logical IDs pending a real
  mission persistence/FK integration. No public API is introduced.
- In the existing `AtomicAuthorizationStore.commit_authorization`
  transaction, reserve the maximum cost and hard limits together with
  permit, audit and approval consumption. Before actual execution, call
  claim in the durable permit-claim/action-intent transaction; ensure
  permit/lease revocation and actual argument binding remain authoritative.
  Derive the upper bound and action digest from trusted actual arguments,
  not a model's declared estimate. No tool is enabled by budget accounting.
- Runtime adapters must enforce reserved time/request/step/cost bounds
  before every action, stop at caps, reconcile provider/CI/compute usage
  and detect overruns. Unknown provider billing is conservatively charged;
  this is not guaranteed exact USD accounting. Counters use BIGINT; an
  extreme unrepresentable aggregate fails the transaction, retaining the
  original hold for manual reconciliation.
- Record denials, transitions and overrun incidents in a durable
  append-only policy/outbox audit with tenant-aware access, operator alerts,
  cancellation and credential revocation. The reservation table itself
  retains transition metadata but is not a complete append-only event
  store or database-role/RLS security boundary.
- D-04 still needs broader resource leases/repo locks, heartbeat/fencing,
  scheduler integration and recovery of in-flight side effects. S-05
  still needs owner provisioning and real runtime/gateway hard enforcement.
  D02 is proven only after the PostgreSQL race suite passes.

## Verification

Run from repository root using the existing virtual environment:

```powershell
.venv\Scripts\python.exe -m pytest packages/domain-contracts/tests/test_budgets.py -q
.venv\Scripts\python.exe -m pytest packages/platform-core/tests/test_budgets_integration.py -q
```

The second suite is opt-in through the existing `AEO_TEST_DATABASE_URL`
contract, pointing only at an explicitly authorized, disposable database
migrated through 0009. It creates random isolated tenant/goal/mission
fixtures and removes only those fixtures. Without that variable it skips.
The unit suite verifies typed caps, scope, accounting-month and validation
invariants. The integration suite exercises independent PostgreSQL
transactions with concurrent competing reservations, idempotent reserve,
release/claim races, settlement replay, per-dimension limits, rollback,
expiry recovery, scope isolation, stale goal versions, unknown costs,
overruns and no quota reset.
