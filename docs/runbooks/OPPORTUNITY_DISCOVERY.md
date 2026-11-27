# CI opportunity discovery — bounded O01/O02 acceptance slice

## Audit and scope

The previous worker already implemented deterministic asset/workflow fingerprints,
three-run activation, two-run sustain hysteresis, a seven-day rolling window,
24-hour reopen cooldown, historical evidence links, human triage preservation,
and read-only `GATHER_EVIDENCE` assessments. The existing portfolio preflight
also rejects repository WRITE access when a linked assessment is
`GATHER_EVIDENCE` (reason `EVIDENCE_REQUIRED`). The triage API changes review
status only; accepting an opportunity is not a write permit.

The concrete gaps were failure-only selection before deduplication (which
retained old failures even after a later success), dedup identity including the
workflow display name, missing exact source filtering/active-scope checks,
unbounded observation selection, numeric confidence inconsistent with the low
causal-confidence assessment, and lack of explicit persisted dedup and
risk-decision evidence. The implementation fixes those gaps in the existing
CI discovery path, without adding a second generator or migration.

## Bounded processing

The production entry point remains
`aeo_worker.opportunity_analysis.handle_github_opportunity_analysis`.
Its trusted worker transaction reads the existing source connection, validates
the leased job's tenant, type and source binding (when a worker lease is
provided), and locks the asset then source. The source must be an active,
read-only GitHub repository matching the asset's canonical URL; paused,
failed, errored or mismatched sources do not reconcile candidates. The handler
does not accept caller-provided findings, confidence, approval, or outcomes.

The query is scoped by tenant, asset, exact `github:{repository}` source key,
workflow-run observation type and event-time window. It reads successes and
nonterminal states as well as failures. The deterministic parser requires
the poll normalizer's canonical run ID, attempt and timezone-aware update time
matching the observation timestamp. Title and summary must agree on workflow
and state; arbitrary alert text and failure substrings in workflow names cannot
constitute a failure. Accepted public/internal projections only are supported.
The evidence is the stored normalized poll metadata, not independently fetched
artifact bytes or verified root-cause evidence.

For each logical run, select the greatest attempt then greatest update time.
Equal-time contradictory latest values are incomplete input, not a tie to
resolve arbitrarily. Group the latest remaining failures by exact source,
asset, case-folded workflow display name. This is a symptom cluster, not proof
that the failures have a shared root cause. Existing stable asset/workflow
fingerprints and IDs are retained, relying on the canonical source/asset
binding. A workflow display-name collision/rename remains a limitation;
a stable numeric workflow identity is not part of the legacy projection.

The bounds are 5,000 observation rows, 200 candidate clusters and 5,000 existing
CI findings per asset per scan. Read one sentinel beyond each limit to detect
truncation. Invalid/malformed/future/conflicting input or exceeded bounds
records an explicit no-action decision and skips the entire candidate
reconciliation; it does not expire existing candidates based on a partial
scan. This is bounded local observation processing, not completeness of the
upstream CI population. Missing data or ageing out a window must not be
interpreted as remediation.

## Durable decisions and lifecycle

Each evaluated source scan writes a `discovery.decided` audit record with
the source ID, review time, digest of the actual input projection, and
`DiscoveryDedupReport` (raw observations, distinct runs, superseded/replayed
observations, conflicting runs, invalid observations, current failed runs
and candidate clusters). Per-cluster decisions include the stable fingerprint,
opportunity ID, count, risk decision, and disposition. Skipped scans explicitly
record unavailable, incomplete, or bounded status; their digest is not a
completeness assertion. No raw observation text is copied into the scan audit.

At ten or more current distinct failures the signal severity is high, but
causal confidence remains ordinal low. The numeric legacy finding confidence
is 0.25, a low-band UI compatibility placeholder, **not a calibrated
probability**. Repetition alone provides neither causal evidence nor
authority. Every generated structured assessment contains:

- `decision.disposition = INVESTIGATE`
- `decision.confidence_band = low`
- `decision.signal_severity = medium | high`
- `decision.selected_action = GATHER_EVIDENCE`
- `decision.risk_class = R0`, `decision.write_authorized = false`

The contract excludes direct patch, branch creation, PR and deployment.
Competing hypotheses and disconfirming tests remain explicit. Neither an
actual mission nor a write job is created by discovery. Human acceptance is
triage only; the existing independent mission/scheduler/authority gates must
still be enforced. This change does not alter the mission lifecycle or
authority implementation.

A stable digest of the logical failed run population and branch grouping
prevents repeated snapshots/attempts with the same failure population from
updating the opportunity/outbox. If earlier representative references age
out of the input window, the assessment may refresh to current evidence.
The raw observations remain persisted; links identify representatives used
in generated assessments, not every redundant alert. An expired opportunity
reopens only after cooldown with a genuinely new logical failed run whose
event time follows expiry (a historical run with a new attempt or snapshot
does not qualify). Earlier linked evidence and outbox versions remain.
Human accepted/deferred/rejected statuses are not reset by analysis.
Existing legacy assessments remain readable; proposed candidates refresh
to the new typed decision when evaluated, but human-triaged records are
not rewritten.

## Verification

No schema migration was required; all fields use the existing JSON assessment
and audit columns introduced by migration 0010. This task does not depend on
the amended 0018 world-event migration or its unverified constraints.

Final local command (only the previously authorized existing disposable DB):

```text
uv run --no-sync pytest apps/worker/tests/test_opportunity_analysis.py apps/worker/tests/test_opportunity_analysis_integration.py apps/api/tests/test_opportunities.py -q --tb=short
```

With `AEO_TEST_DATABASE_URL` pointing to that database, the final combined
run passed **25 tests in 4.46 seconds**, including six real PostgreSQL
integration cases and nineteen unit/API tests. No database/schema creation,
migration or external service was attempted.

Actual PostgreSQL acceptance exercises:

* Twenty distinct persisted normalized failure signals on one workflow and
  concurrent recomputation yield one finding, one opportunity, twenty evidence
  links, one proposal outbox event, high signal severity and low causal
  confidence, explicit R0/INVESTIGATE, and no queued job. An unrelated source
  observation is excluded. A later failure snapshot of the same logical run
  leaves the proposal/outbox unchanged.
* Twenty persisted updates to one run count once; they do not meet activation
  threshold. Two more distinct failed runs form one cluster. Newer success and
  higher attempt ordering suppress older failures and expire the candidate
  without deleting evidence.
* Same-time contradictory rows (equivalent UTC timestamp representations),
  malformed projection, bounded scan, and source pause fail closed without
  candidate mutation.
* Hysteresis, cooldown, old-event suppression, historical-run retry
  suppression, genuinely new run reopening, immutable fixture event times,
  human triage preservation, and actual database-backed job lease/source
  binding are exercised.

The fixture uses actual GitHub normalization of controlled local fixture
payloads, actual PostgreSQL rows and service transactions, no mock discovery
facts or external credentials. Only the database session factory and, in
elapsed-window tests, the clock are injected.

## Remaining O01/O02 scope

This establishes **CI symptom clustering** on persisted normalized workflow
events, not the general O01 incident-alert collector. There is no existing
Alertmanager/telemetry incident collector in this repository path, so no
generic cross-source root-cause incident grouping, maintenance suppression,
or independently verified incident identity was invented. The W02 signed
event inbox, upstream completeness, artifact re-verification, real
production alert workloads, owner adjudication, LLM/statistical discovery,
and calibrated confidence are separate work. Existing scheduler WRITE denial
was audited, not changed or tested end-to-end by this slice. Production
deployment and general incident acceptance remain unclaimed.
