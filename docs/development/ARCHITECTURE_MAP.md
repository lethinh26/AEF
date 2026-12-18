# Implementation architecture map

The repository implements the architecture in `architechture/docs` as a modular monolith. Directories are ownership boundaries; they are not separate deployable services by default.

| Area | Owns | Current foundation |
|---|---|---|
| `apps/api` | HTTP boundary, request validation, health and control-plane routes | Sources, observations, asset/claim World Model, opportunities and health APIs |
| `apps/worker` | Durable asynchronous work | PostgreSQL job claiming, unique lease owners, heartbeat/cancellation, source-level rate-limit deadlines, GitHub ingestion, artifact orphan cleanup and claim materialization |
| `apps/web` | Operator Control Center | Overview, Sources, Evidence, World Model and Opportunity Inbox |
| `packages/domain-contracts` | Versioned events and API error shapes | Immutable Pydantic event envelope |
| `packages/platform-core` | Configuration, database sessions, outbox, jobs, assets/claims and artifact storage | SQLAlchemy, PostgreSQL, S3-compatible adapter, upload reservations |
| `infra/migrations` | Canonical relational schema evolution | Foundation plus GitHub observer, retry-deadline and artifact-reservation migrations |

## Trust boundaries

- The API and worker are trusted application processes; external connector payloads remain untrusted data.
- Model output will not receive direct database, filesystem or host-shell access.
- Future side effects must pass through a policy enforcement gateway before a sandbox or connector executes them.
- Artifact bytes live in object storage; their tenant, classification, size and digest belong in PostgreSQL metadata.
- V0 source access is read-only. The current bootstrap does not expose repository write or production deployment operations.

## Transaction rules

- Domain state mutation and its outbox event are committed in the same database transaction.
- Job enqueueing can participate in the caller's transaction.
- Workers claim jobs with `FOR UPDATE SKIP LOCKED` and a unique owner token per claim; job handlers must be idempotent because a process can die after performing work and before recording completion.
- Heartbeats renew a five-minute lease every 30 seconds. Lease loss or worker cancellation stops the handler; GitHub sync and opportunity writes re-check the lease inside their persistence transaction.
- GitHub Retry-After deadlines are persisted monotonically on the source even when the observing worker loses its lease; manual force sync cannot bypass known deadlines. A successful older in-flight sync cannot clear a newer cooldown. Stale recovery reuses elapsed deadlines only when no incomplete sync began after them; otherwise it pauses the source for operator review. Queued or stale sync jobs with missing or malformed source references are dead-lettered before handler execution.
- Artifact PUTs require a committed 24-hour reservation. Upload and final persistence lock reservation rows in sorted order; cleanup locks expired reservations and checks all-tenant metadata, observation and outbox references before S3 deletion. PUT/DELETE threads settle despite repeated cancellation. Legacy orphan S3 objects without reservation rows are outside this sweep.
- Consumers must record inbox deduplication with `mark_event_processed` in the same transaction as their state mutation before acknowledging event processing.

## Current implementation boundary

The V0 Shadow Brain currently observes the configured Clucky and New-API repositories, stores paginated GitHub observations with repository-ID-fenced canonical links and replay watermarks, applies source-level rate-limit cooldowns, persists digest-verified artifacts with reference-aware orphan cleanup, materializes repository metadata claims with observation provenance, and exposes deterministic CI opportunities for human triage. Both repositories completed a fresh local synchronization on 2026-11-22. Goal lifecycle, richer bitemporal claims, authenticated user/asset ACLs, policy decisions, agent runtime and independent verification remain subsequent implementation work.
