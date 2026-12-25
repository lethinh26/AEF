# Signed world events: W01/W02

## Scope and trust boundary

The prior repository metadata projection in `aeo_worker.world_model` updates
current claims by arrival order, and GitHub ingestion was polling-only. This
slice adds a separate signed event inbox, preserving contradictory dependency
assertions and CI event versions rather than treating arrival order as truth.
It does not rewrite existing repository metadata claims or the legacy
`/v1/world/claims` projection.

Only the server-installed ingress accepts evidence. An exact configured
service-worker principal, tenant, source connection, asset and provider must
match the active database records. For GitHub, the immutable binding also pins
the exact repository slug, canonical URL and numeric repository ID. For internal
dependency sources the binding pins the subject asset, collector provider
(`dependency_static` or `dependency_runtime`), source identity and allowed
target asset IDs. All configured assets must be active and in the same tenant.
A changed binding is rejected rather than silently changing source provenance.

Configure a distinct strong HMAC secret (32–128 bytes) per source; secrets must
come from trusted installation configuration, never an HTTP request or DB
payload. `SignedWorldIngressRegistry` rejects reused source IDs and reused keys
within the installed map. Operators must also avoid key reuse across independent
installations. HMAC-SHA256 is checked against the exact request bytes before JSON
parsing. Unknown sources, invalid signatures, duplicate JSON keys, invalid
timestamps and malformed/unsupported events fail closed. The body limit is
256 KiB, with an additional reverse-proxy limit and rate-limit/retention policy
needed for deployment. No external GitHub calls are made.

The signed body digest, normalized typed payload, source-binding digest, first
receipt time and event time are retained. Raw GitHub payloads, signature,
credentials, free text, author/branch data and unneeded metadata are not stored.
A digest is not a signature after the raw body has been discarded; provenance
means the installed authenticated ingress accepted the signed assertion.
Source attestation is not independent verification of source truth, code,
deployment, or complete telemetry.

## Installation contract

The application includes the world events router. At startup, optional
`AEO_WORLD_EVENT_MANIFEST_NAME` selects a manifest from `/run/secrets`.
`aeo_platform.world_event_installation.load_world_ingress` uses the bounded
mount reader and composes only the exact declared source bindings with their
separate mounted keys. Invalid configuration fails startup rather than
installing an unrestricted registry. Apply 0018 before enabling ingress.
Shutdown clears the registry; startup reloads the mounts.

For code-level illustration, the equivalent server-installed registry is:

```python
from aeo_platform.world_events import SignedWorldIngress, SignedWorldIngressRegistry
from aeo_api.routes.world_events import router

# Obtain installed_binding, authenticated_service_principal and secret from
# a trusted server-only provisioning mechanism. Never derive them from HTTP.
ingress = SignedWorldIngress(
    authenticated_principal=authenticated_service_principal,
    binding=installed_binding,
    secret=mounted_secret_bytes,
)
application.state.world_event_ingress_registry = SignedWorldIngressRegistry((ingress,))
application.include_router(router)
```

The registry is absent by default; ingress returns 503 until explicitly installed.
The route does not allow caller-supplied tenant selectors, credentials, or
collector registration. Production secret provisioning and reverse-proxy
configuration remain operator responsibilities.

HTTP routes (all relative to `/v1/world/events`):

| Method | Path | Authority |
| --- | --- | --- |
| POST | `/sources/{source_id}/ingest` | Exact configured source HMAC |
| GET | `/sources/{source_id}/cursor` | Authenticated human + all associated asset ACLs |
| GET | `/sources/{source_id}/workflow?run_id=...` | Authenticated human + subject ACL |
| GET | `/sources/{source_id}/workflow/history?run_id=...&limit=...` | Same |
| GET | `/dependencies/{subject_asset_id}?target_asset_id=...&environment=...&revision=...` | Authenticated human + both asset ACLs |
| GET | `/sources/{source_id}/dependency/history?target_asset_id=...&environment=...&revision=...&limit=...` | Same |

The header protocol is `Content-Type: application/json`,
`X-GitHub-Delivery` (UUID), `X-GitHub-Event` (`workflow_run` or the internal
`dependency_assertion` event), and `X-Hub-Signature-256` (`sha256=<hex>`).
Internal collectors use the same envelope with separate registered keys. The
ingress service can also be called from a trusted service-owned transaction:
`await ingress.ingest(session, event_type=..., delivery_id=..., signature=..., body=...)`.

The minimal internal dependency payload is:

```json
{
  "kind": "dependency_assertion",
  "scope": {
    "target_asset_id": "<authorized target UUID>",
    "environment": "staging",
    "revision": "<40 or 64 lowercase hex commit digest>"
  },
  "event_time": "2026-01-01T12:00:00Z",
  "present": true
}
```

This protocol accepts explicitly signed positive or negative assertions, not
untrusted model output and not an inferred absence from missing data. Real
dependency scanners/tracers and operator-approved provisioning of their sources
are outside this slice. No proprietary source body is needed.

## Temporal semantics

* An event is uniquely identified by the source, entity, version, UTC event
  time and normalized payload digest. A GitHub run's version is the attempt
  number; higher attempts win before comparing update time within an attempt.
* A receipt is uniquely identified by tenant, source, and delivery ID. An exact
  replay is idempotent; reuse of the delivery ID with different signed bytes
  or event identity fails 409. Different receipt IDs for identical logical
  events reference one immutable event. GitHub delivery IDs are not part of
  the HMAC body; aliases are therefore bounded to 32 per event.
* A late event remains in history but cannot move a current head or cursor
  backwards. Equal-time different normalized states are retained; no arbitrary
  tie-breaker chooses one as truth. At most 32 distinct variants per source,
  entity, version and time are accepted.
* Dependency scope is subject asset, target asset, environment and exact
  revision. Compare the latest event time **within each source**, not globally
  across different clocks/sources. Positive/negative disagreement among
  current source heads returns `DISPUTED` with both evidence records.
  A new explicit assertion from the same source may resolve a contradiction
  at a later event time; previous evidence remains in bounded history.
* One or more agreeing available sources yields `REPORTED`, not CONFIRMED.
  No evidence, or a known pinned source missing/unavailable for that scope,
  yields `UNKNOWN` unless remaining evidence still demonstrates a dispute.
  Disputes are derived deterministically from durable events; the legacy claim
  table is not populated with dependency edges. Read APIs enforce tenant
  membership and live ACLs for both ends of a dependency, and check current
  source status. Source revocation does not silently certify agreement.
* The separate cursor is committed atomically with the delivery, event and audit
  record. It records logical event count, unique delivery count, highest source
  event time and last accepted receipt. It is **not** a completeness watermark.
  Poll `world.source_cursors`, CI metric populations, source sync timestamps,
  opportunity triggering and Goal OS freshness remain untouched.

Every query is explicitly bounded (history 1–100 rows, source fan-out 32).
History returns the latest bounded slice, not an unbounded export or a full
bitemporal as-of query. Production retention/erasure, collector-specific
freshness and coverage contracts, explicit owner conflict adjudication and
large-scale rate limits remain separate work.

## Migration and verification

`0018_world_events` follows `0017_pr_delivery`. It creates
`world.signed_event_sources`, `world.signed_events`,
`world.signed_event_deliveries` and `world.signed_event_cursors`. Evidence rows
are protected from UPDATE using the existing immutable-history trigger.
Composite source/event FKs and uniqueness retain tenant scope. The amended
migration additionally creates the exact `source_connections(tenant_id,id,asset_id)`
unique constraint and composite source FK and guards cursor inserts/updates
against inconsistent receipt bindings, regressing time and invalid counts.
On fresh PostgreSQL 17, migration through 0018 and Alembic check passed.
Seven database tests covered source and cursor guards, duplicate deliveries,
event ordering, contradictory claims, signed HTTP ingestion and ACLs. Five API
tests covered installation, rejection and registry cleanup.

Point `AEO_DATABASE_URL` and `AEO_TEST_DATABASE_URL` at the same disposable
database. Run `uv run alembic -c infra/migrations/alembic.ini upgrade head` first.

```text
uv run --no-sync alembic -c infra/migrations/alembic.ini check
uv run --no-sync pytest packages/platform-core/tests/test_world_events_integration.py -q
uv run --no-sync pytest apps/api/tests/test_world_event_routes.py -q
```

Set `AEO_TEST_DATABASE_URL` only to that disposable migrated database. The
PostgreSQL suite provisions unique synthetic tenant rows and does not use
external network or production credentials. For real HTTP acceptance it
overrides only the identity dependency and DB session factory; HMAC and
persistence remain actual. This is a bounded local W01/W02 slice, not a live
GitHub delivery, authenticated production collector, general world graph or
deployment acceptance claim.
