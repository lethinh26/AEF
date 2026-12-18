# GitHub Shadow Observer runbook

## Selected repositories

- `lethinh26/Clucky` — public.
- `lethinh26/Llms-System` — private New-API repository.

The configured connector is read-only. It observes repository metadata, commits, pull requests, issues and GitHub Actions run metadata. It does not download source code, diffs, workflow logs or artifacts, and it cannot create branches, commits, issues or pull requests. Clucky is public and can be observed anonymously; New-API is private and requires the token below.

## Create the credential

Create a GitHub fine-grained personal access token for the account that can read both repositories:

1. Open GitHub Settings → Developer settings → Personal access tokens → Fine-grained tokens.
2. Select only `lethinh26/Clucky` and `lethinh26/Llms-System` under repository access.
3. Grant repository permissions:
   - Metadata: Read-only (GitHub requires this permission).
   - Contents: Read-only.
   - Issues: Read-only.
   - Pull requests: Read-only.
   - Actions: Read-only.
4. Do not grant any write permission. Set an expiry and rotate the token when it expires.
5. Add the token to the ignored local `.env` file as `AEO_GITHUB_TOKEN=...`. Do not paste it into chat, source files, command-line arguments or logs.

The existing `gh` CLI login is intentionally not reused: its `repo` scope is broader than the AEO observer needs.

## Start and sync

For local process development, restart the API and worker after editing `.env` so both load the new credential. For the container stack:

```powershell
docker compose -f compose.yaml -f compose.application.yaml up --build -d
```

Open `http://127.0.0.1:3210/sources` and choose **Sync repositories**. The worker also polls active sources every 15 minutes. Evidence appears at `http://127.0.0.1:3210/evidence`.

The connector follows GitHub's pagination links for each collection, with a hard limit of 100 pages per collection. It accepts GitHub's canonical numeric `/repositories/{id}/...` pagination links only when the numeric ID matches the repository metadata response and the resource suffix is unchanged; HTTPS and `api.github.com` remain mandatory. If another page remains after the page budget, the sync fails closed with `github_pagination_limit_reached`; it never records a partial snapshot as complete. Filtered Actions workflow-run searches using `created` also fail closed when `total_count >= 1,000` because GitHub caps those search results. Unfiltered workflow-run pagination is allowed beyond 1,000, subject to the 100-page/10,000-record budget. Incremental sync stores independent collection watermarks in `world.source_cursors` and replays a two-day overlap for commits, pull requests and issues, plus a 30-day overlap for workflow runs. Commits and issues use GitHub's `since` filter, pull requests are read newest-updated first until the overlap boundary, and workflow runs use a 30-day `created` filter. Workflow observations include `updated_at` in their event identity so queued/in-progress/completed states are retained; opportunity analysis deduplicates updates by run attempt. Other observation IDs remain deterministic, so overlap replay does not create duplicate observations.

GitHub 429/secondary-rate-limit responses and 5xx responses are retried by the durable worker. A 403 is treated as a secondary limit when the response message indicates a secondary rate limit or abuse detection, even if `X-RateLimit-Remaining` is nonzero. A supplied `Retry-After` is preserved without a 24-hour cap. When `X-RateLimit-Remaining` is zero, a usable `X-RateLimit-Reset` is mandatory and the worker waits for the later of Retry-After and reset; without a usable reset, the source is failed closed and requires operator reactivation even if Retry-After is present. Headerless or malformed secondary 403/429 responses with primary quota remaining wait at least 60 seconds. Delays too large for the database timestamp range saturate at the maximum representable timestamp and remain blocked. The upstream deadline is persisted as `world.source_connections.retry_after_at`, survives job dead-lettering and stale-lease recovery, and cannot be bypassed by the manual **Sync repositories** action. A worker that loses its lease while handling a rate limit persists the observed cooldown monotonically without requiring the old lease; a successful sync that began before a newly observed cooldown cannot clear it. A stale sync with a known future deadline is rescheduled at that deadline. An expired known deadline is cleared and retried immediately only when no incomplete sync began after it; if a later in-flight sync may have observed a newer unpersisted limit, or no deadline survived at all, recovery fails closed with an unknown-deadline sentinel and dead-letters the stale job. Queued or stale jobs with missing or malformed source references are dead-lettered rather than consuming retries or leaving unclaimable `running` rows. The Sources page requires an operator to verify GitHub's reset guidance before choosing **Sync repositories**; that explicit action clears only an unknown-deadline sentinel, never a known GitHub deadline. Non-retryable authentication, permission, not-found and pagination-bound errors are dead-lettered and put the source in `error`. After correcting the credential or repository configuration, choose **Sync repositories** to explicitly reactivate eligible sources, subject to any outstanding upstream cooldown.

Each job claim receives a unique lease owner. The worker renews its five-minute lease every 30 seconds, cancels the handler when ownership is lost or the worker is cancelled, and verifies the lease in the same database transaction that persists observations, claims, cursors and opportunities. A stale GitHub sync job is not reclaimed before the source's persisted retry deadline. An elapsed deadline is reusable only when no incomplete sync started after it; otherwise recovery pauses the source and requires an explicit operator retry rather than guessing a shorter cooldown. Jobs with malformed or missing source references are dead-lettered before handler execution.

Object payloads are content-addressed by SHA-256. `ArtifactStore` verifies the digest before PUT, and `GET /v1/observations/{id}` verifies downloaded bytes against the digest stored in PostgreSQL before returning the payload. Before PUT, the worker commits a 24-hour `infra.artifact_upload_reservations` row, then locks all reservation rows in sorted key order until every sibling PUT has settled. It renews the 24-hour TTL after successful uploads before releasing those locks. This prevents cleanup from racing a slow or cancelled upload; boto3 PUT/DELETE threads are awaited through repeated cancellation before their database locks are released. The final persistence transaction also locks reservation rows in sorted order. Partial uploads, lease loss and transaction rollback leave the reservation for delayed cleanup. The hourly cleanup sweep locks expired reservations and checks `infra.artifact_metadata`, `world.observations.payload_ref` and `infra.outbox_events.payload_ref` across all tenants before deleting an S3 object. Shared content-addressed objects are retained whenever any tenant or record references them. Artifact metadata is created only for observations actually inserted, so duplicate source events with changed payloads do not create new metadata-only references. This reservation sweep does not discover legacy S3 objects that were orphaned before migration `0006` and have no reservation row; metadata-only legacy records are conservatively retained. Future writers of `payload_ref` must participate in the same reservation/locking protocol.

Repository snapshots also update the repository asset metadata and materialize source-backed claims for default branch, language, privacy, archive and fork state. A changed value supersedes the prior active claim while retaining its evidence. Open `http://127.0.0.1:3210/world` or call `/v1/world/assets` and `/v1/world/claims` to inspect the inventory and provenance.

API checks:

```powershell
Invoke-RestMethod http://127.0.0.1:8100/v1/sources
Invoke-RestMethod http://127.0.0.1:8100/v1/observations?limit=20
Invoke-RestMethod http://127.0.0.1:8100/v1/opportunities
```

## Initial deterministic opportunity rule

The first inbox rule creates a candidate when the same repository/workflow has at least three failed runs in a rolling seven-day window. It groups across branches but retains each branch and observation as evidence. The score is a transparent heuristic, not an expected-value estimate; the confidence value is not calibrated. The candidate recommends read-only investigation only and must not be treated as a root-cause diagnosis or authorization to change code. See [ADR 0008](../adr/0008-deterministic-ci-opportunity-seeding.md).

Candidates that fall below the threshold as observations leave the seven-day window are marked `expired` only while still proposed. Their evidence remains available. If the signal returns, an expired candidate can reopen; accepted, deferred and rejected decisions are preserved. Recompute and sync scheduling skip an already active job for the same source.

## Troubleshooting

- `github_token_missing`: configure `AEO_GITHUB_TOKEN` and restart API/worker.
- `github_authentication_failed`: token expired, revoked or malformed.
- `github_permission_denied`: verify repository selection and read permissions, especially Actions for workflow runs.
- `github_resource_not_found`: verify repository spelling and that the token can access the private repository.
- `github_rate_limited`: inspect the source's `retry_after_at`; the durable worker honors GitHub's `Retry-After` or primary reset deadline, and manual Sync will not bypass it.
- `artifact_persistence_failed`: check PostgreSQL and the S3-compatible object store health.
- `github_pagination_limit_reached`: the collection exceeded the 100-page/10,000-record safety bound, or a filtered workflow-run search reached GitHub's 1,000-result cap; review the repository/time window before raising any local bound.

- `github_repository_not_configured`: source đã bị loại khỏi `AEO_GITHUB_REPOSITORIES`; bootstrap tự pause source và scheduler không enqueue lại cho tới khi repository được cấu hình lại.
- `worker_lease_expired`: a stale sync without a safely reusable persisted deadline is dead-lettered and the source is paused with an unknown-deadline sentinel. Verify GitHub's reset guidance, then explicitly choose **Sync repositories**; the action clears only this sentinel. A known future deadline remains enforced, and stale jobs whose source row is missing are dead-lettered.
- `artifact_orphan_cleanup_failed`: inspect PostgreSQL locks and S3 health. Cleanup is reference-aware and retries on the next hourly sweep; do not manually delete content-addressed objects without checking all tenant references.

Never solve an access problem by granting write permissions. If a permission is missing, add only the corresponding read-only permission.
