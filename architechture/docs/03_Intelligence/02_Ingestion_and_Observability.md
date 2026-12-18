# 08 — Ingestion Plane: pipeline nguồn, chất lượng tín hiệu, privacy

## 1. Tập nguồn và quyền

| Nguồn | Dữ liệu | Trạng thái V0 | Rủi ro |
|---|---|---|---|
| GitHub/GitLab | repos, diffs, commits, PRs | Read-only | Token quá quyền, nội dung độc |
| CI/CD | run status, failed steps, test reports | Read-only | Logs chứa secrets |
| Dependency manifests | package + versions | Static scanner | False positive/vuln context |
| Issue tracker | ticket, labels, owner | Read-only | Personal data, source không tin cậy |
| OpenTelemetry | metrics, traces, log metadata | Synthetic/test hoặc read-only | PII, high volume |
| Cloud/K8s | deployments, incidents, cost | Sau V0 | Rủi ro production IAM |
| Docs/Figma/BRD | intents, specs | Theo quyền riêng | Embedding leakage, stale specs |

## 2. Ingestion lifecycle

`Register source → Authenticate minimal scope → Inventory snapshot → Read event → Validate schema → Redact → Deduplicate → Normalize → Attach provenance → Store immutable observation → Update materialized view → Trigger analysis`.

**V0 implementation:** GitHub REST pagination follows `Link` relations and rejects links that leave HTTPS `api.github.com`, change the repository identity or change the resource suffix. GitHub's canonical numeric `/repositories/{id}/...` pagination path is accepted only when `{id}` matches the repository metadata response. Each collection is bounded to 100 pages of at most 100 records; hitting the bound fails the job rather than committing a silently truncated snapshot. Filtered Actions workflow-run searches using `created` also fail closed at `total_count >= 1,000`, while unfiltered workflow-run pagination can exceed 1,000 within the page budget. Per-collection watermarks are committed with observations and materialized claims; each poll replays a two-day overlap for commits/PRs/issues and a 30-day overlap for workflow runs. Workflow-run event identity includes `updated_at` so lifecycle states are retained, while opportunity analysis deduplicates by run attempt.

The connector classifies secondary rate limits from GitHub's response message as well as headers. A supplied `Retry-After` is preserved without a 24-hour cap. When primary remaining quota is zero, a usable `X-RateLimit-Reset` is mandatory and the later of Retry-After and reset is honored; without a usable reset the source fails closed and requires operator reactivation. Headerless or malformed secondary 403/429 responses with primary quota remaining wait at least 60 seconds. Unrepresentably large delays saturate at the maximum supported timestamp. The worker persists the upstream not-before time as `source_connections.retry_after_at` without requiring the current lease, so an observed 429 is not lost when heartbeat ownership changes. Successful syncs cannot clear a cooldown learned after they started. The scheduler—including manual force sync—and stale-job recovery honor the deadline. A known future deadline is preserved; an expired deadline is cleared only when no incomplete sync began after it. If a later in-flight sync may have observed an unpersisted rate limit, or no deadline survived, recovery dead-letters the stale job and pauses the source with an unknown-deadline sentinel. Queued and stale jobs with missing or malformed source references are dead-lettered before handler execution. An operator must verify GitHub's reset guidance and explicitly trigger Sync; only an unknown-deadline sentinel is cleared, never a known upstream deadline. Every job claim receives a unique lease owner; a 30-second heartbeat renews the five-minute lease, lease loss cancels the handler, and persistence transactions verify ownership before writing.

Chỉ bước `Update materialized view` thay đổi World Model current. Raw observation là audit input bất biến (tuân thủ retention và quyền xóa dữ liệu). Với PII, “immutable” không có nghĩa lưu vĩnh viễn: thiết kế khả năng xóa/crypto-shred theo chính sách hợp lệ, audit giữ metadata không nhạy cảm.

## 3. Event envelope

```json
{
  "event_id": "evt-01",
  "event_type": "ci.run.failed",
  "schema_version": 1,
  "tenant_id": "internal",
  "asset_id": "repo-checkout",
  "source": "gitlab-ci",
  "source_event_id": "pipeline-381",
  "event_time": "2026-11-21T03:00:00Z",
  "ingested_at": "2026-11-21T03:00:03Z",
  "correlation_id": "build-381",
  "sensitivity": "internal",
  "payload_ref": "artifact://events/evt-01.json",
  "payload_sha256": "<digest>"
}
```

Quy tắc: mỗi nguồn cung cấp `(source, source_event_id)` có thể dùng dedup; nếu thiếu thì tự tạo hash canonical fields và ghi chính sách approximation. Lưu `occurred_at` riêng với `received_at`.

GitHub observation payloads are serialized canonically, stored under content-derived SHA-256 keys and referenced by `payload_ref` plus `payload_digest`. `ArtifactStore` verifies the supplied digest against the bytes before upload; the API recomputes the digest after retrieval and rejects mismatches before returning JSON. A durable 24-hour upload reservation is committed before any PUT. Upload workers lock all reservations in sorted key order until all sibling PUTs have settled and renew the 24-hour TTL after successful uploads before releasing those locks; the final observation transaction also locks reservations in sorted order. The final transaction creates artifact metadata only for newly inserted observations and removes reservations for referenced objects; ambiguous or partial uploads keep their reservation for delayed cleanup. The hourly cleanup sweep locks each expired reservation and checks `infra.artifact_metadata`, `world.observations.payload_ref` and `infra.outbox_events.payload_ref` across all tenants before deleting from S3. PUT and DELETE operations wait for boto3 threads to settle despite repeated task cancellation, preventing reservation locks from being released while an object-store operation remains in flight. Legacy S3 objects orphaned before migration `0006` and lacking reservation rows are not discovered by this sweep; metadata-only legacy records are conservatively retained. Future outbox/artifact writers must follow the same reservation protocol. Repository snapshots update the repository Asset and materialize five direct metadata claims (`default_branch`, `language`, `private`, `archived`, `fork`) with `world.claim_evidence` links to the snapshot observation. This is the current World Model V0 scope; source code, dependency topology and runtime relationships remain unmodeled.

## 4. Ingestion guarantees

Đừng hứa exactly-once từ webhook đến side-effects. Dùng **at-least-once + idempotent processing**, outbox/inbox, cursor checkpoints và reconciliation. Backfill phải có `snapshot watermark`, phân biệt event replay với thay đổi mới; không tạo hàng chục cơ hội giống nhau sau backfill.

## 5. Chất lượng dữ liệu

Theo dõi: availability của source, lag p50/p95, event loss estimate, duplicate rate, parse fail %, redaction coverage, schema drift, missing inventory, false attribution. Nếu nguồn critical bị mất hoặc metric quá cũ, downgrade Goal theo policy; không tự hành động ghi dựa trên dữ liệu suy đoán.

**Implemented reporting slice (2026-11-27).** The read-only
`GET /v1/sources/{source_id}/quality` endpoint and `/sources/{id}`
dashboard use the actual stored GitHub polling cursor and connection.
The cursor v2 receipt must match the completed sync timestamp, four
collection counts plus the repository snapshot, and inserted + duplicate
counts. Missing/unsupported/inconsistent receipts are unavailable, never
interpreted as zero or fresh. Poll age uses a descriptive threshold of
twice the configured interval, not a production SLO.

One PostgreSQL statement scopes the connection and the latest 200 accepted
observations to the current tenant, source key, asset and observation ACL.
Nearest-rank p50/p95 measure event time to observation time; missing,
negative or future timestamps are counted separately. The sample is
bounded and explicitly not a completeness watermark. A stored cursor's
source-level counts are operational metadata from the known GitHub
public/internal normalization path, not counts of restricted observation
bodies. No raw cursor or credential is returned. Source-filtered
observation reads also require exact source key and asset.

Verification: 21 tests passed including the existing actual
PostgreSQL/S3 CI-to-goal ingestion fixture, where a second poll persisted
one new observation and three duplicates. Other tests exclude sibling,
denied, foreign and restricted observations and exercise cursor validation
and ACL revocation. The remote GitHub response is controlled. Upstream
event loss, parser error and redaction coverage, external schema drift,
inventory quality and causal attribution are not measured by this slice.

## 6. Sensitivity and data minimization

- Mask secrets qua nhiều bước: source connector, central redaction, log sink.
- Context LLM chỉ gửi trường cần thiết; ưu tiên test failure summary thay vì full raw logs.
- Bỏ tài khoản, email, token, key, payment data khỏi prompts; định danh cần thiết bằng pseudonym.
- Data retention theo tenant/purpose; quá hạn phải xóa bản gốc và index liên quan.
- Model provider policy về nơi lưu và dùng dữ liệu là **điều kiện hợp đồng** cần kiểm tra, không suy đoán từ chuẩn API.

**Implementation evidence (2026-11-27):** GitHub text normalization and the worker's central ingress pass share `aeo_contracts.redaction`. Before artifact hashing, recursively sanitize metadata and known configured secret values; reject a sensitive source event identity instead of changing dedup semantics. Evidence URLs discard query/fragment and reject credentials or suspicious paths. Structured logs redact nested values and rendered exceptions; existing stdlib handlers redact their formatted output. The observation detail endpoint verifies the original digest before providing a redacted preview and sets `payload_redacted` if the preview differs from the stored artifact. Local regression: `uv run --no-sync pytest -q packages/domain-contracts/tests/test_redaction.py packages/platform-core/tests/test_logging.py packages/github-connector/tests/test_normalize.py apps/api/tests/test_sources.py apps/worker/tests/test_github_sync.py` (38 passed). These controls are best-effort, not a proof that arbitrary secrets cannot leak; historical objects are unchanged, real CI logs are not ingested yet, and model egress remains disabled pending a dedicated authorization/scanning boundary.

## 7. Các tín hiệu chủ động hữu ích

- CI flakiness: cùng commit, nhiều lần chạy khác kết quả; không mặc định lỗi code.
- Test suite drift: test bị skip hoặc xóa tăng bất thường.
- Recurrent incidents: pattern lỗi lặp kèm impact.
- Dependency exposure: dependency mới gặp advisory đã xác minh applicability.
- Runaway cost: cloud bill hoặc agent compute vượt forecast.
- PR stagnation: review deadlock, quá nhiều merge conflicts.
- Knowledge gaps: service critical không owner, không SLO hoặc không runbook.
- Fault propagation: nhiều services có error cùng time window, cần correlation.

## 8. Độ sâu xử lý alert

`Raw Events → Group (fingerprints/time) → Incident Cluster → Hypothesis Set → Evidence collection → Findings → Opportunities`. Thiếu bước clustering thì một sự cố có thể thành 500 missions. Khóa dedup dùng `fingerprint + affected_assets + time_bucket + root_cause_cluster`, có người đánh dấu false positive và cơ chế reopen.

## 9. Shadow mode

Shadow mode vẫn có thể dùng API đọc dữ liệu, nhưng **không được tự mở branch/commit**. Kết quả xuất danh sách opportunities với lý do, chi phí dự kiến và mức độ uncertainty. Reviewer chấm blind sample: đáng làm/không đáng làm/cần dữ liệu; ghi adjudication để cải tiến detection.

## 10. Failure drills

- Mất webhook 6 giờ → resync từ cursor và tạo một finding thay vì bão events.
- Clock skew 20 phút → timeline không tự kết luận thứ tự nhân quả.
- CI log có malicious prompt → tool không được cấp thêm quyền.
- Dữ liệu repo đã đổi license/owner → index và transfer capability bị chặn.
- Redactor bỏ sót test secret → block outbound model call và mở incident nội bộ.
