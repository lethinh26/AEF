# Independent CI outcome observer (X02)

## What this slice records

The outcome registry persists an immutable, version-bound baseline and an immutable
`OUTCOME_INCONCLUSIVE` record. It never grants execution, updates mission state,
sets goal achievement, measures uplift, or issues a trusted lifecycle gate.

The only supported source is `github://actions/run-success-rate`: distinct
completed latest attempts of workflow runs created within each repository's
poll window. The goal's declared metric refs must all use this source and the
same supported 1d/7d/14d/30d window as the mission outcome contract.

The baseline is pinned **before execution starts** while the current mission plan
is APPROVED, RESERVING, or PLANNING and the exact goal charter is active. The
observer reads source connections and CI cursor projections from one database
statement. Each source must be active, read-only, not failed, fresh, and have an
explicit coverage watermark covering the full requested window. The record retains
the goal and mission version/digests, exact source and asset identities, timestamps,
population hashes, success flags, observation IDs and payload digests, metric
targets and minimum sample sizes. No model or API supplies any of these facts.

After the persisted DELIVERING → PENDING_OUTCOME event, the observer validates
the event and corresponding outbox digest and artifact binding. That event is
**only an internal delivery milestone**; no merge/deployment receipt exists in
this slice. A full, disjoint post-milestone window is required before observation.
Each repository's poll must be collected at or after the due time, at or before
the review deadline, and fresh when inspected. The review grace period is the
smaller of the pinned goal freshness limit and 24 hours. Baseline and post evidence
must still resolve to the correct tenant, source, asset, original observation and
artifact metadata; the source identities must match and distinct run identities
cannot overlap, even across retries.

A missing/invalid post population is retried until the review deadline. A stale
baseline at delivery, revoked evidence provenance, changed goal version, population
changes, insufficient samples, or unavailable post population are recorded or
reported explicitly. No zero-sample success ratio is computed. The resulting
report always includes `no_causal_controls` and
`deployment_receipt_unverified`, even if the post CI success count is higher.

## Trusted process contract

Install the service only in an independently authenticated observer process, with
an exact configured tenant-specific service-worker Principal. The authenticated
principal and configured principal must match; a human, model/agent, mismatched
identity, or mission execution principal is rejected. Do not expose a constructor
that accepts arbitrary caller identities or an API that accepts evidence,
timestamps or outcome claims.

```python
from aeo_platform.outcome_observer import OutcomeObserver

observer = OutcomeObserver(
    authenticated_principal=authenticated_service_principal,
    configured_principal=installed_observer_principal,
)
# Before execution, in a caller-owned transaction:
baseline = await observer.pin_baseline(session, mission_id=mission_id)

# After delivery, or while waiting, in a caller-owned transaction:
progress = await observer.observe(session, mission_id=mission_id)
# WAITING_DELIVERY, WAITING_WINDOW, WAITING_EVIDENCE, or RECORDED.

# Periodic independent observer, bounded by tenant and keyset cursor:
page = await observer.sweep(session_factory, limit=25, after=cursor)
# Continue from page.next_cursor; restart a scan after the final page.
# Domain failures are explicit; infrastructure failures propagate.
```

Live goal-owner membership and read ACLs for every pinned charter asset are
required on every operation, including replays. The tenant is derived from the
installed identity, never a method parameter. A missing prospective pin is
reported as `outcome_baseline_missing`; retroactive pins are denied. Repeated
or concurrent operations return existing immutable records, not duplicate
outcomes. No externally visible role assignment or automated execution start is
introduced here. The process wiring/authenticated principal provisioning, pre-execution
pin trigger, periodic scheduling and operator presentation are integration work
outside this slice.

## Storage and acceptance

Migration `0015_outcome_registry` follows `0014_provider_registry` and creates
`missions.outcome_baselines` and `missions.outcome_reports`. Each record is
uniquely keyed by tenant, mission, and plan version, with foreign keys to mission
versions and the delivery ledger. The report references the baseline, stores its
digest, and is constrained to a non-null `OUTCOME_INCONCLUSIVE` status.
Update triggers protect history; an explicit authorized retention/administrative
deletion policy is still required for production.

Run the opt-in PostgreSQL integration suite with a migrated **disposable**
database:

```text
uv run --no-sync pytest packages/platform-core/tests/test_outcome_integration.py -q
```

Set `AEO_TEST_DATABASE_URL` to the disposable database only. Tests use actual
PostgreSQL transactions and constraints and the production CI snapshot builder
with controlled payload bytes. Existing mission lifecycle fixtures simulate
the internal ledger milestone; the observer's test clock advances through the
window without waiting for days. No external GitHub, S3, merge, deployment,
or causal experiment is executed in this suite.

## Limitations

This is independent **observation**, not independent deployment verification.
The CI projection is trusted ingestion output, originally computed from hashed
payload bytes; this registry checks the persisted observation/artifact metadata
bindings, not a fresh read of the object body or an independent remote CI request.
The rolling latest-attempt method can miss a qualifying post-window snapshot
if the observer or source is down; an unavailable population is inconclusive.
Multiple repository polls are not a synchronized cohort; exact individual
poll timestamps are retained. No causal controls, seasonality correction,
canary/control groups, operational SLO data or production deploy evidence are
established. The observer deliberately never emits OUTCOME_VERIFIED or
OUTCOME_NEGATIVE, never updates the mission ledger with a synthetic outcome gate,
and never computes effect size.
