# 04 — Goal Operating System: định nghĩa trách nhiệm dài hạn

## 1. Goal không phải task hoặc OKR text

Goal phải là thực thể **kiểm soát được bằng máy**, có owner, ranh giới, measurement, time horizon, risk appetite, funding, policy và exit criteria. `Tăng chất lượng sản phẩm` là intent chưa thể thực thi; `giảm lỗi checkout làm mất đơn mà không tăng tỷ lệ đặt hàng trùng` là goal có thể refinement.

### Goal contract tối thiểu

```yaml
api_version: aeo/v1alpha1
kind: EngineeringGoal
metadata:
  id: goal_checkout_reliability
  tenant_id: internal
  owner_user_id: head_of_engineering
  version: 7
spec:
  objective: 'Giảm lỗi checkout do nguyên nhân kỹ thuật'
  asset_scope: [svc-checkout, svc-order, svc-inventory]
  horizon: '2027-03-31'
  measures:
    - id: checkout_availability
      sli: 'successful_checkout_api_calls / eligible_checkout_api_calls'
      target: 0.999
      window: 30d
      source: 'otel://metrics/checkout'
      min_sample_size: 10000
  guardrails:
    - 'duplicate_orders_rate <= baseline + 0.0001'
    - 'security_incidents == 0'
    - 'p95_latency_ms <= 450'
  autonomy_profile: branch_only
  spending:
    usd_per_month: 150 # số giả định
    usd_per_mission: 15
  escalation:
    stale_measurement_hours: 24
    impact_threshold: high
  stop_conditions:
    - 'owner_revokes'
    - 'policy_violation'
    - 'budget_exhausted'
status:
  lifecycle: ACTIVE
  last_evaluated_at: null
```

### Các trường khó nhưng phải có

- **Metric definition:** tử/mẫu, population, tỷ lệ lỗi nào bị loại, sampling, delay, timezone.
- **Leading vs lagging indicators:** test failure là leading; customer-impact có thể lagging.
- **Counter-metrics:** tối ưu latency không được phá an toàn dữ liệu, tối ưu build time không được bỏ test.
- **Confidence & freshness:** cảnh báo khi metric nguồn hỏng, thiếu samples, dashboard lệch thời gian.
- **Goal owner:** người quyết định trade-off khi mục tiêu xung đột.
- **Consent/contract boundary:** mục tiêu chỉ bao phủ assets đã được chủ sở hữu cấp quyền.

## 2. Goal graph và xung đột

Goal không độc lập. `Checkout Reliability` phụ thuộc `Payment Idempotency`, `DB Health`, `Deployment Stability`. Có các cạnh `supports`, `conflicts_with`, `depends_on`, `owned_by`, `measured_by` có provenance. Mỗi cạnh có trạng thái verified/inferred/obsolete và thời điểm xác nhận.

**Xung đột ví dụ:** Goal A tăng tốc checkout, Goal B tối thiểu chi phí cloud, Goal C giữ fraud detection. Nếu AEO đề xuất bỏ một bước fraud check để giảm latency, hard policy chặn; chỉ sau đó optimizer mới cân nhắc trade-off hợp lệ. Không được biến chuyện này thành “model chấm điểm chọn mục tiêu”.

### Priority arbitration

1. Hard constraints trước (bảo mật, pháp lý, ownership, approval, ngân sách).
2. Phân loại sự cố tức thời và mức độ nguy hiểm.
3. Ưu tiên theo goal charter do người thiết lập (ví dụ critical customer SLO trước technical debt bình thường).
4. Nếu hai Goal cùng cấp conflict, tạo `GoalConflict` có bằng chứng và lựa chọn, yêu cầu human owner quyết định; không tự đổi SLO.
5. Ghi decision + phiên bản goal + timestamp để audit.

## 3. Goal lifecycle

`DRAFT → VALIDATING → ACTIVE → DEGRADED → SUSPENDED → CLOSED`.

- `DRAFT`: mô tả chưa đạt schema, chưa đủ nguồn đo.
- `VALIDATING`: owner và measurement checks; chạy shadow observation để kiểm tra SLI.
- `ACTIVE`: có quyền phát hiện opportunities trong scope.
- `DEGRADED`: tín hiệu thiếu/stale; chỉ điều tra read-only, không tự tăng quyền.
- `SUSPENDED`: chủ sở hữu tạm dừng, tất cả mission write-side bị tạm dừng/thu hồi token.
- `CLOSED`: đóng theo lý do, lưu bằng chứng và archival. Goal có thể reopen bằng phiên bản mới.

## 4. Goal-to-Mission decomposition

Không biến một goal thành một prompt vô hạn. Loop theo chu kỳ:

1. Load goal, phiên bản policy và snapshot observations.
2. Kiểm tra điều kiện hoạt động, metric freshness, budget/owner.
3. Sinh các candidate opportunities, dedup với mission đang chạy.
4. Ước tính impact/time/cost/risk với khoảng bất định.
5. Qua policy và portfolio scheduler.
6. Cấp mission token có giới hạn; không sửa goal charter từ mission.
7. Sau completion, cập nhật evidence/measurement; nếu chưa thể đo outcome, đánh dấu `PENDING_OUTCOME`.

## 5. Các lỗi thiết kế Goal OS

- **Goal drift:** AI diễn giải “ổn định” thành “không release”. Chống bằng metric + guardrails + change control.
- **Goodhart:** tối ưu chỉ số test coverage bằng test vô nghĩa. Chống bằng independent quality assessment và counter-metrics.
- **Stale objectives:** chiến lược doanh nghiệp đổi nhưng goal không đổi. Cần owner review định kỳ và TTL.
- **Conflicting ownership:** repository có nhiều team. Mọi thay đổi ngoài scope cần quyền mới.
- **Silent metric outage:** không đo được không có nghĩa đạt mục tiêu.
- **Goal starvation:** tối ưu những goal dễ đo, bỏ goal không có telemetry. Cần coverage score và chủ sở hữu xác nhận thiếu dữ liệu.

## 6. Goal OS UI/API

- `POST /goals` (owner-only), `POST /goals/{id}/activate`, `PATCH /goals/{id}` version-check, `POST /goals/{id}/suspend`, `GET /goals/{id}/evidence`, `GET /goals/conflicts`.
- Trang Goal Detail: status, metric actual vs target, uncertainty, asset scope, resource budget, opportunity queue, mission ledger, guardrails, ownership, last reviewed.
- Dashboard không hiển thị “99.9%” nếu mẫu dữ liệu thiếu; luôn hiển thị window và sample count.

## 7. Acceptance criteria

**Implementation evidence (2026-11-27):** The trusted worker supports the explicit source `github://actions/run-success-rate` for 1d, 7d, 14d and 30d windows, ratio targets 0–1. For each authorized repository the denominator is distinct runs created within that repository's latest successful poll window whose latest attempt is completed; success is conclusion `success`. Running attempts are excluded. The aggregate sums numerators and denominators, keeps each repository's own poll time, and checks freshness on every source; this is a polling snapshot, not an atomic cross-repository observation. The projection is committed with the original hashed observation/artifact metadata and source cursor. Unstable pagination, malformed runs, missing evidence metadata, uncovered windows, source outage or revoked ACL cannot establish a fresh measurement. The collector batches current-charter samples, rechecks the actual projection, persists observation references and population digests, and exposes them in the goal evidence UI/API. A zero population is insufficient evidence, not a success. The PostgreSQL/S3 fixture integration uses the actual connector, worker, storage and Goal OS service, with a controlled GitHub HTTP response; live CI telemetry, external SLI sources, guardrail enforcement and outcome attribution remain separate requirements.

Một goal không được ACTIVE nếu thiếu owner, scope, ít nhất một metric/observable criterion hoặc policy mode. Khi metric bị stale, không mission write-side mới. Khi owner revoke, tất cả tool credentials liên quan bị thu hồi, mission được đưa vào trạng thái an toàn.

Regression: the connector, CI metric projection, PostgreSQL/S3 pipeline and Goal OS suites passed 73 tests with explicit disposable database and loopback S3 endpoints (`AEO_TEST_DATABASE_URL`, `AEO_TEST_S3_ENDPOINT`). Frontend typecheck, lint and production build passed. The integration test is `apps/worker/tests/test_ci_goal_pipeline_integration.py`; the GitHub response is synthetic, while artifact PUT/GET and PostgreSQL persistence are real.

**Machine-evaluable guardrail slice:** a versioned charter now accepts
`{kind: metric_threshold, id: ci_floor, metric_id: ci_success, comparison: gte, threshold: 0.95}`.
The metric ID must reference a declared measurement (including a separately
declared counter-metric). Comparisons are finite numeric `gte`, `lte` or `eq`
only; no free-form expression is executed. The same source, window, charter
version, minimum sample count, freshness and current CI provenance checks apply.
A threshold breach degrades an active goal, records the evaluated guardrail in
audit/outbox, and blocks current/new write authority. Objective target attainment
is distinct from satisfying a safety threshold. Historical descriptive entries
retain their original representation, but are explicitly unverified and block
branch-only activation/write eligibility until an owner publishes a new measurable
charter. Read-only goals can retain descriptions for observation. Existing persisted
charters are not automatically rewritten. The illustrative baseline-relative
expression above is not interpreted; baseline-based/cross-goal rules, additional
trusted collectors, physical process stop and browser deployment acceptance remain open.
The 49-test domain/authority/Goal API/CI pipeline suite passed, including an
actual PostgreSQL test of a fresh threshold breach fencing a previously claimed
permit and refusing an unclaimed permit without refunding the started hold.
