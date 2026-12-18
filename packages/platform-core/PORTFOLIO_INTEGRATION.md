# Durable portfolio scheduler (D-02/D-03/D-04/D-05/D-06)

## Registration and scope

Migration `0013_portfolio_scheduler` follows `0012_governance_authority`.
Register `aeo_platform.portfolio_models` before Alembic reads shared
`Base.metadata`. Six new tables: portfolio.scheduler_configs,
mission_priorities, decision_records, resource_leases, resource_lease_events
and attention_queue. No scheduler config, capacity, identity, or lease is
seeded. PostgreSQL guards prevent UPDATE of versioned inputs, decisions and
lease events, and enforce forward-only lease state and immutable fence/binding.
Direct database DELETE/TRUNCATE/other administrative writes must be restricted
by deployment roles; migration does not establish RLS or retention policy.

All service entry points use a caller-owned AsyncSession transaction.
Authenticated actor identity must come from trusted OIDC/session or explicitly
provisioned scheduler/runtime identity, never model JSON. Tenant organization
lock first, then the existing global and tenant authority locks, then
mission/resource/budget rows, consistent with 0012 and the budget ledger.
Commit before dispatching or returning a mutation receipt. On ambiguous
transaction outcomes, re-read state; a replayed receipt is not a grant.

## Operator inputs and scheduling service

`aeo_platform.portfolio`:

- `publish_scheduler_config(session, actor=..., config=SchedulerConfig(...),
  expected_version=0)` publishes initial operator configuration. Subsequent
  versions require current expected_version. Active tenant admin/security_admin
  only. Configuration specifies bounded mission, per-goal, sandbox, CI and
  provider slots, reserved emergency capacity, lease TTL, starvation/review
  windows, minimum admission budget floor and explicitly authorized scheduler
  service-worker IDs. No runtime/model may provision its own capacity.
  A config change fences existing leases rather than retroactively granting
  resources; these remain occupied until reconciliation.
- `publish_mission_priority(session, actor=..., mission_id=...,
  priority=PrioritySpec(...), expected_version=0)` publishes versioned
  operator-only hints: emergency tier, bounded priority, optional deadline,
  dependency mission IDs and coarse benefit/cost/confidence estimates. Only
  proposal/eligibility/approved states can change hints. Dependencies must
  exist in the same tenant and be acyclic. The estimates are explicit
  operator estimates, not calibrated or measured value. Unknown is retained.
- `schedule_portfolio(session, actor=..., operation_id=...)` runs a bounded
  deterministic greedy tick. Actor is a current tenant admin or explicitly
  provisioned authenticated scheduler service_worker. It loads actual
  APPROVED missions; resolves durable 0012 warrant, active owner and
  membership/ACL, goal/version/health, current policy and controls via PDP;
  checks dependency status and any linked opportunity's assessment, version
  and expiry. A discovery GATHER_EVIDENCE assessment does not authorize a
  write mission; that candidate is routed to evidence review. Manual approved
  missions without linked opportunity are supported.

The scheduler orders by emergency, starvation age, current goal share,
deadline, bounded operator value/risk/priority score and stable mission UUID.
Older normal work past the starvation threshold outranks newer normal work;
emergency never preempts running work. Goal max share is enforced independently.
The resource solver admits at most one write lease per tenant repository asset
and conflicts read vs write conservatively; multiple reads can coexist. It
holds one mission/worker, provider and sandbox slot per allocation and one
CI slot if the warrant allows RUN_TESTS. Normal jobs cannot use reserved
emergency share of any required slot pool. These are logical, operator
provisioned quotas, not a claim about live Docker/CI/provider availability.
Deduplication prevents simultaneous allocations for the same opportunity.
No path-level write overlap analysis is claimed; same-repository write
missions serialize. Cross-tenant aliases of the same physical repository
require deployment-level canonical provisioning/global lock coordination.

The scan considers at most 500 approved missions per tick, records truncation,
and rotates windows past previously considered oldest work when oversized.
Age is the persisted approval timestamp (mission updated_at in APPROVED).
Each considered candidate receives a disposition/reason including WAIT,
DEFER, GATHER_EVIDENCE, ESCALATE or ALLOCATE. No candidate is silently counted
as selected. A no-selection decision has an explicit NONE reason and review
deadline. Invalid dependencies/authority/evidence never grant a lease.

### Important: slots are allocated; money is not reserved at this stage

The scheduler locks and reads the existing tenant-month, goal-month and
mission budget accounts via the real budget ledger. Missing/blocked accounts
or caps exceeding the current goal/mission charter deny. All hard units
(cost micro-USD, requests, steps, elapsed seconds) are checked. The frozen
snapshot records actual free capacity and the solver subtracts admission
floors **virtually within this tick** to avoid optimistic over-admission.
Nothing in this check changes ledger balances or creates a reservation.
Another operation may consume budget after the tick. Each subsequent
provider/tool action must obtain its own actual ledger reservation and
single-use claim. Every decision explicitly records budget_reserved=false.

Selected missions atomically receive a durable resource lease and transition
APPROVED -> RESERVING using the actual mission service, persisted current PDP
decision and exact warrant. No direct mission state updates. This edge
requires CURRENT_AUTHORITY, not BUDGET_RESERVED. The scheduler resolver
does not attest budget reservation, plan validation, sandbox health or
safe execution. The next RESERVING -> PLANNING gate still requires an actual
budget reservation for the trusted next action. Do not double-reserve an
entire mission budget just to satisfy that gate; coordinate actual action
reserve/claim/settle with planning/runtime. Claim the resource lease first,
before a planning action consumes the admission floor. Resource lease and
actual budget authorization are separate requirements.

The tick commits immutable decision, resource lease, mission transition,
audit/outbox and attention rows in one transaction. Any selected transition
failure aborts the entire tick; retry with fresh facts, not a partial receipt.
Exact operation_id replay requires the same currently authorized actor and
returns the original historical decision with replayed=true, never another
allocation or claim. A new evaluation uses a new ID and supersedes the
previous decision. Decision snapshots include goal/plan/warrant/policy
versions, spec/warrant/opportunity digests, actual PDP decision IDs, budget
account capacities, occupied resources and explicit estimates and alternatives.
No prompts, code, credentials or raw external responses are stored in them.
`get_portfolio_decision(session, actor=..., decision_id=...)` restricts full
portfolio records to tenant admin/scheduler. Do not expose these records to
a generic asset reader.

## Runtime ownership and fencing

`get_resource_lease(session, actor=..., lease_id=...)` returns the lease
to its exact authenticated runtime owner or tenant scheduler/admin. A lease
ID and database-generated monotonic fence are identity/version pins, not
bearer credentials.

`claim_resource_lease(session, actor=runtime_principal, lease_id=...,
fence=...)` transitions ALLOCATED -> ACTIVE once. It rechecks the current
warrant/epoch, persisted scheduling inputs, opportunity/dependencies, actual
budget floor, mission phase RESERVING, TTL and absolute deadline. Replayed
claim returns newly_claimed=false; do not start another worker. Claims
reserve ownership only, not tool permission, budget or sandbox existence.

`resource_lease_current(session, actor=runtime_principal, mission_id=...,
lease_id=..., fence=...)` checks a claimed ACTIVE lease under the same
tenant-first lock order. Returns false on mismatch, expired lease, changed
scheduler config/authority epoch, stale goal/policy/warrant/opportunity/
dependencies, missing/blocked budget account or invalid mission phase.
An unavailable DB cannot grant execution. The trusted runtime must carry
these exact lease pins, call this in the same transaction before every
provider budget claim and tool permit mint/claim, and continuously observe
its execution fence/cancellation. Do not accept lease booleans or fence
identifiers from the model. The native runtime production composition now
requires both lease pins and checks them on provider admission/budget
claim, tool permit authorization/claim and execution polling. The local
PostgreSQL/Git/Docker fixture exercises that boundary. Worker dispatch,
heartbeat supervision, durable checkpoints and independent stop
reconciliation are still required.

`heartbeat_resource_lease(session, actor=runtime_principal, lease_id=...,
fence=...)` renews only an unexpired, valid ACTIVE lease, bounded by the
allocation's original absolute deadline (minimum of warrant expiry and
mission max elapsed time from allocation). Heartbeat cannot extend the
warrant, authority epoch or resource caps. An invalid fence transitions
to RECONCILIATION_REQUIRED; no resurrection. Runtime identity must be
unique/authenticated and claim replay must not be used for duplicate starts.

`sweep_resource_leases(session, actor=scheduler)` detects TTL expiry,
revocation/config drift and invalid phases. `request_lease_reconciliation
(session, actor=runtime_or_scheduler, lease_id=..., fence=...)` voluntarily
fences ownership. Both preserve occupancy; issued tool permits for the
mission are marked revoked, claimed permits cancel_requested, and an
attention item is recorded. A fenced lease is never renewed, even if
authority is later restored. No automatic release on crash, stale heartbeat
or timeout; no reallocation of the same mission because the canonical
lifecycle has no approved resume/replan edge. Expired leases continue to
block conflicting work and slot quotas.

`reconcile_resource_lease(session, actor=scheduler, lease_id=..., fence=...,
expected_row_version=..., resolver=installed_observer)` is the only release
path. The scheduler/independent observer is not the lease owner. Requires
RECONCILIATION_REQUIRED, exact lease revision, persisted mission in a safe
non-running phase, no unknown external checkpoint effects, and current
request-bound proof of worker/sandbox stop, revoked credentials and
reconciled external effects from an installed independent trusted adapter.
Proof has a short deadline and evidence digest; it is persisted in the
lease event. Actual DB budget reservations must be released/settled and
tool permits not issued/claimed/cancel_requested. Never refund a started
or unknown side effect merely because lease expires. Missing/false/stale
proof or unsettled work denies. Acknowledging an attention item does not
release capacity. Actual process stop, credential revocation and external
reconciliation are not implemented or simulated as production authority.
The lease release is an observed safe resource release, not mission success.

## Human attention and decision replay

`list_attention_queue(session, actor=..., limit=100)` lists pending items
for current active goal owner or tenant admin. `acknowledge_attention(session,
actor=..., item_id=...)` records acknowledgement with current owner/admin
check, not an approval or cancellation. Items deduplicate by tenant, mission,
reason while pending and track recurrence/review deadline; new occurrences
may reopen after acknowledgement. Evidence/authority/configuration blocks,
starvation and reconciliation are routed to owner attention. Actual delivery
of notifications, conflict arbitration UI, review-window scheduling and
automatic escalation cadence remain integration work.

The registered `/v1/portfolio` API and `/portfolio` web page expose the
human control surface. Tenant administrators manage scheduler configuration,
mission priorities, ticks, decision snapshots and occupied leases; attention
reads/acknowledgements follow current goal ownership or admin authority.
Mutations use durable idempotency keys and versioned edits/stop requests
use If-Match. The same-origin proxy only forwards these explicit operations,
never claim, heartbeat, physical stop attestations or lease release.
PostgreSQL HTTP tests exercise the actual registered application with a
controlled authenticated-identity dependency; browser proxy tests, typecheck,
lint and production build pass. This is not browser SSO or physical
reconciliation acceptance. Initial concurrent configuration publication on
an unprovisioned tenant still needs a dedicated CAS race test.

`aeo_platform.portfolio_order.replay_schedule(snapshot,
counterfactual_config=...)` is a pure, deterministic historical replay.
It reproduces order and rejected alternatives, or tests alternate slot/
ranking constraints using pinned historical facts. It returns tentative
CandidateDecision rows without leases or mission event IDs. It does not
write a DB, issue a permit or make model calls. It refuses changed admission
floor since that invalidates the observed capacity inputs. Historical replay
does not prove a counterfactual mission would actually deliver value.
D-06 calibrated causal benefit/cost estimation still needs measured outcomes,
evidence and calibration datasets; the implementation deliberately retains
unknown estimates instead of manufacturing confidence.

## Validation and remaining integration

```powershell
.venv\Scripts\python.exe -m pytest packages/platform-core/tests/test_portfolio_order.py -q
.venv\Scripts\python.exe -m pytest packages/platform-core/tests/test_portfolio_integration.py -q
```

The PG suite uses `AEO_TEST_DATABASE_URL` only for a disposable authorized
PostgreSQL DB migrated through 0013. It uses randomized tenant fixtures,
actual durable policy eligibility, mission/lease and budget transactions;
other mission transition gates and independent stop proofs are synthetic
fixtures. No actual provider, sandbox, Git, credential or external effect
is executed. Covers concurrent same/different tick, two goals same repo,
slots, real budget capacity, replay, atomic rollback, immutable decisions,
claim/heartbeat, revocation/TTL retaining occupancy, reconciliation blocked
by unsettled started budget, owner attention, cycle prevention, budget
drift and oversized-queue rotation.

D-02/D-03 have durable decision/greedy scheduling implementations; D-04
has actual resource ownership lease lifecycle and ledger capacity integration
and the native runtime factory enforces lease fencing and action
reservations. Real worker supervision and stop/reconciliation adapters
remain open. D-05 has the durable
attention queue/acknowledgement, not UI/notification/owner arbitration.
D-06 has deterministic counterfactual replay and explicit uncertainty, not
calibrated empirical value estimates. Live rate-limit/CI backpressure,
cross-tenant physical capacity allocation, task DAG planning, automatic
safe preemption/resume, production change windows and end-to-end deployment
remain outside this backend assignment. No acceptance criterion is waived.

