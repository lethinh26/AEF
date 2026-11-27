# Governance integration (domain foundation)

This note describes the boundary of the S-03, S-06, D-01 and M-04 implementation.
It does not declare those stories production-complete.

## Entry points

- `aeo_contracts.governance`: immutable, extra-field-forbidden contracts for principals, charter and ACL scopes, warrants, controls, action requests, request-bound safety facts, approvals, policy decisions, permits and outcome/claim-denial audit records.
- `aeo_platform.governance.evaluate_eligibility(request, snapshot, now=...)`: advisory D-01 decision for a proposed warrant. It does not activate a mission or issue a permit.
- `evaluate_action(request, state, now=...)`: pure action-level PDP. An ALLOW is advisory.
- `GatewayAuthorizer(store).authorize(request)`: commits an auditable decision and, only for a committed ALLOW, returns a permit. `claim_for_execution(request, permit)` is the subsequent execution gate. Both are async.
- `AtomicAuthorizationStore`: required adapter boundary; no production implementation ships in this change.

The V0 policy is conservative: one asset per warrant; exact pinned full Git commit
SHA; explicit permitted base branches at organization, goal, asset ACL and warrant
levels; branch writes only on the warrant's `aeo/` branch in sandbox; staging
merge/deploy require verified evidence and at least one current human approval.
Production and explicitly forbidden tools are denied. Permits last at most 30
seconds and are single-use. Controls target the whole system, a tenant, or
conjunctive goal/mission/asset/principal selectors within a tenant. Freeze
preserves otherwise-authorized reads; stop, revoke and quarantine deny matching
actions. Unknown tool names fail schema validation.

## Required production sequence

1. Resolve tenant and principal from authenticated service/session state. Resolve
   legal owner, current charter and goal version, asset ACL and base branch/commit
   existence from trusted stores. Load controls explicitly; do not synthesize an
   empty list on a failed lookup. Narrow a proposed warrant against the actual
   organization, goal and asset grants. Persist the D-01 decision, and recheck
   authority in the transaction that activates the warrant.
2. At each PEP, validate the tool-specific arguments and resolve the *actual*
   tool, resource, environment, Git refs, immutable artifact and exhaustive
   affected paths. Compute `digest_tool_arguments` on normalized JSON (reject
   duplicate keys first) and construct an internal ActionRequest. Do not accept
   a proposal's claimed digest, risk, approval, identity or safety facts as
   authoritative. Audit rejected malformed proposals without storing raw inputs.
3. Implement `load_action_state` using the current trusted policy version,
   relevant authority epoch, active warrant, controls, authenticated human
   approvals and request-bound safety facts. Verify canonical/no-follow paths
   against the real sandbox mount, filesystem and tool-specific semantics.
   Resolve data-class/egress/secret restrictions, attestation, live quota/rate
   and resource lease availability. Resolve artifact verification/evidence and
   applicable independent approval count. The domain's lexical checks are
   supplementary; a boolean in a model proposal is never an attestation.
4. Implement `commit_authorization` in a database transaction. Lock relevant
   authority, mission/warrant, leases, budget and approval rows; verify current
   versions, epoch, expiry and live safety facts; reserve all resource limits,
   consume selected approvals exactly once, append immutable decision and
   persist the unused permit atomically. A conflict, failed audit, stale snapshot
   or uncertain transaction result must not return an executable permit.
   Reconcile orphan reservations/permits after ambiguous commit results; never
   retry a side-effect blindly.
5. Immediately before the side effect, rebuild the request from the actual args
   and re-resolve canonical paths and artifact. Call `claim_for_execution`.
   Implement the store claim as a transactional exact persisted-permit match,
   expiry/current authority/version/revocation check, live quota/lease/safety
   validation and one-use state transition with durable action intent. Record
   rejected claims through `append_claim_denial`. No connector may bypass this
   gate; no raw permit received from an agent is itself proof of authorization.
6. Persist execution outcomes using `ActionOutcomeAudit` linked to decision
   and permit IDs, reconcile actual budget and external correlation/idempotency
   state, and release reservations. Reconcile unknown external outcomes before
   retrying. Use append-only tenant-scoped audit/outbox storage and retention,
   never raw arguments or secret-bearing logs.
7. Store global/scoped controls under authenticated owner/security authority;
   update relevant authority epochs and revoke outstanding permits/approvals.
   Persist revoked warrant status so removing a freeze or control does not
   resurrect a revoked warrant. Cancel running work, revoke scoped credentials,
   reconcile in-flight side effects and mark compensation or manual recovery
   when required. Re-enable a scope only through authorized, audited procedures.

## Verification and remaining work

Targeted local suite:
```powershell
.venv\Scripts\python.exe -m pytest packages/platform-core/tests/test_governance.py -q
.venv\Scripts\python.exe -m ruff check packages/domain-contracts/src/aeo_contracts/governance.py packages/platform-core/src/aeo_platform/governance.py packages/platform-core/tests/test_governance.py
```

The suite covers scope/identity/tenant/version matching, unsafe lexical paths,
recursive protected patterns, base-branch binding, evidence requirements, global
and scoped controls, approval expiry/consumption/digest/dual control, immutable
redacted audit contracts, fail-closed gateway decisions and one-use claims with
a test-double store. It is not an integration test of atomic database
reservations, persistent append-only audit, real authentication/approval UI,
sandbox symlink containment, actual connector-side enforcement, token broker,
or cancellation of an in-flight external action.

Before enabling writes, implement the production adapter and authenticated
management interfaces, connect every PEP, and demonstrate transactional
concurrency, approval replay, actual filesystem containment, policy/audit
outages, revoke/claim races, restart reconciliation and cancellation with
isolated fixtures. No external write path or credentials are introduced here.
