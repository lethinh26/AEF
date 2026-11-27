# 32B — Implementation Backlog: phân rã công việc tới cấp story/kiểm thử

> Đây là backlog tổ chức theo phụ thuộc và testability, **không phải yêu cầu làm tất cả trong V1**. Mã `P0` = bắt buộc trước mọi write action, `P1` = vertical slice, `P2` = nghiên cứu mở rộng. Mỗi story chỉ hoàn thành khi có test và observability tương ứng.

## Implementation snapshot — 2026-11-27

| Story | Current state | Implemented boundary |
|---|---|---|
| `G-01`–`G-03` | Partial | Typed charter/SLIs/budget, owner and scope checks, lifecycle, fresh-version measurements, optimistic concurrency, idempotency, audit/outbox and authenticated API. Trusted GitHub Actions run success-rate collection, population evidence and current-source rechecks integrated and verified on PostgreSQL/S3. Typed metric guardrails with live evidence, breach degradation, audit and permit fencing; legacy descriptive safeguards fail closed for branch-only goals. 49 tests, web typecheck/lint/build and 10 proxy tests passed. Other collectors, baseline-relative/cross-goal safeguards and live telemetry acceptance remain open |
| `G-04`, `G-07` | Partial | Goal dashboard, charter editing, lifecycle actions, evidence/freshness, review interval and bounded 60-second rotating worker sweep of active goals; stale/revoked goals degrade with audit/outbox. Browser login/acceptance and review notification delivery remain open |
| `G-05` | Partial | Authenticated mission list/detail/ledger and proposal, authorization and cancellation UI; approval queue with exact digest confirmation and governance controls/audit UI backed by the real API. Eligible pending CREATE_PR decisions expose the verified bounded text diff, candidate head and reconciled independent test counts; positive HTTP approval requires the current reviewer-bound review digest. Artifact tampering, foreign access, missing/stale digest and replay covered by real PostgreSQL/S3/Docker/Git integration. Conflict owner resolution, broader artifact review formats and browser SSO acceptance remain open |
| `I-01` | Partial | GitHub REST GET-only connector, two configured repositories (`Clucky` and `New-API` display names), fine-grained read-only PAT configured and private-repository access live-verified |
| `I-02` | Partial | Commit/PR/issue/workflow metadata ingestion; repository-ID-fenced canonical pagination; 100-page budget; filtered Actions search cap fails closed at 1,000; per-collection replay watermarks (2 days for commits/PRs/issues, 30 days for workflow runs). Webhook signatures are not applicable to polling; CI logs/artifacts are not ingested |
| `I-03` | Implemented for V0 | Versioned outbox envelope, canonical JSON artifacts, upload-time and read-time SHA-256 verification, durable upload reservations and cross-tenant reference-aware orphan cleanup |
| `I-04` | Partial | Shared connector/central ingress redaction before hashing and persistence; known runtime secret masking, structured and stdlib log formatting, digest-verified redacted observation previews. Independent model egress gate, historical artifact remediation and real CI-log coverage remain open |
| `I-05` | Partial | Repository assets and metadata only; branch, service, owner and dependency inventory remain open |
| `I-06` | Partial | Five direct repository metadata predicates with observation provenance; richer bitemporal verification/conflict model remains open |
| `I-07` | Partial | Authenticated tenant and active asset ACL filters on observer reads and derived evidence, including aggregate counts. Server-rendered observer reads now preserve the authenticated tenant and bearer pair; malformed identity cannot fall back to local access. Source-filtered observation reads match both asset and exact source. Full temporal world snapshot/index and data-class permissions remain open |
| `I-08` | Partial | ACL-scoped per-source quality API and dashboard. Actual cursor v2 receipt reconciles fetched/inserted/duplicate counts including repository snapshot; malformed/unknown cursor and unavailable timestamps fail closed. Sampled event lag p50/p95, missing/invalid time counts, source freshness and retry deadline use one PostgreSQL statement snapshot. Twenty-one tests pass including actual PostgreSQL/S3 GitHub polling replay and restricted/sibling/foreign source exclusion; 18 proxy tests, typecheck/lint/build pass. Upstream loss estimates, parse failure/redaction coverage, external schema drift, inventory quality and long-term SLO monitoring remain open |
| `O-01` | Implemented for V0 | Bounded deterministic CI symptom clustering by exact active source/asset and workflow; greatest attempt/event-time selection before failure filtering. Actual concurrent PostgreSQL recompute of 20 failed runs yields one candidate, 20 evidence links, one proposal event. Generic incident/alert correlation remains open. |
| `O-02`–`O-04` | Partial | Typed hypotheses, alternatives and disconfirming tests; explicit low causal-confidence INVESTIGATE/GATHER_EVIDENCE R0 decision even for high severity, no write authorization. Monotonic event versions, 3/2 failure hysteresis, expiry and 24-hour cooldown with genuinely new logical runs. Goal alignment, calibrated confidence, maintenance suppression and post-mission cooldown remain open |
| `O-06` | Partial | Discovery audit records bounded/invalid/unavailable input, digest, raw/distinct/dedup counts and per-cluster decision/disposition. Twenty-five tests pass including six PostgreSQL integration cases. No inference of upstream completeness or root cause. Full owner review scheduling remains open. See docs/runbooks/OPPORTUNITY_DISCOVERY.md |
| `D-02`–`D-07` | Partial | Durable deterministic scheduler, versioned priorities/configuration, repo and opportunity conflicts, dependency DAG, tenant resource quotas, age/fairness ordering, budget capacity preflight, atomic APPROVED to RESERVING, lease claim/heartbeat/fence/reconciliation, decision replay and owner attention queue. Native runtime enforces claimed scheduler lease at provider and tool admission/claim/current checks with real ledger holds. Authenticated portfolio UI/API integrated. Explicit installed single-slot worker consumes real leases with admission narrowing, heartbeat, expiry sweep and fail-closed provider/oracle checks (27 combined tests passed). Distributed dispatch, independent physical stop/recovery, empirical calibration, notifications and browser SSO acceptance remain open |
| `D-01`, `M-04` | Partial | PostgreSQL-backed eligibility, policy/ACL/epoch checks, one-use action permits and atomic budget reservations with actual gateway integration tests. Real production connector PEPs and runtime sandbox/lease adapters remain open |
| `M-07`, `V-01`–`V-04` | Partial | Owner-pinned protected registry, strict JUnit/JSON reconciliation, real networkless Docker CLI oracle, live lease and separate verification budget hold, sealed baseline/candidate reload, exact report bytes/hash and durable checkpoint. Actual VERIFYING to READY_TO_DELIVER gate; public-only pass fails hidden oracle. Combined suite 81 passed. Baseline is retrospective replay; general CI profiles, deployed independent worker/owner administration, recovery and physical stop evidence remain open |
| `M-01`, `M-09`, `M-10` | Partial | Typed mission protocol, durable immutable plans, checkpoint and transition ledger, CAS/replay and bounded repair rules; owner-authenticated proposal/revision/read/ledger, persisted PDP eligibility and atomic owner cancellation request/mission REVOKE API. Actual external reconciliation, confirmed process stop/compensation and repair scheduling remain open |
| `M-05`, `M-06` | Partial | Pinned Git object snapshots, bounded copy-on-write workspace, typed read/search/patch/diff/public-test tools via real PostgreSQL gateway, path/preimage/artifact checks, and non-root network-none Docker execution. Trusted local startup claims the scheduler lease and preparation budget, pins owner-approved test registrations, reads the exact Git commit, runs a benign Docker health check and rechecks authority before EXECUTING. Three actual Git/PostgreSQL/S3/Docker variants passed, including missing oracle/image denial, single-use start, retained unknown preparation hold, final candidate custody, durable checkpoint, VERIFYING transition, reload and tamper denial. Host-local durable custody with exact container/daemon identity, pre-create/start intent, actual exit/removal observations and independent lease-reconciliation-only recovery integrated across prep/public/protected runners. All 34 opt-in Git/PostgreSQL/S3/Docker and installation tests passed after fixing the Docker inspect template; controlled child-loss tests do not establish production worker death. General DAG execution, arbitrary-step resume, complete host inventory, independent reaper deployment and production process isolation remain open |
| `M-02`, `S-04` | Partial | Durable tenant provider profile versions, admin API/UI, exact mounted-secret reference resolver, approved synthetic tool-call probe receipts, request caps, masked reads, HTTPS/DNS/IP/TLS fences and scoped Git path protections. PostgreSQL/HTTP and Linux mount checks passed; live provider compatibility and broader adversarial acceptance remain open |
| `M-03`, `S-02` | Partial | Native bounded Chat Completions loop, durable mission-scoped provider grants, mounted-secret adapter, egress checks, pinned transport, budget accounting and actual PostgreSQL GatewayAuthorizer/Git/Docker tools. Mandatory resource lease in the production factory, invalidation checks at provider/tool boundaries; combined suite 64/64 passed (earlier intermittent denial, root cause unconfirmed; see RUNTIME_INTEGRATION.md). Live provider, tool credential rotation, worker orchestration and external billing reconciliation remain open |
| `S-01` | Partial | RFC 7662 access-token validation, issuer/subject binding, tenant membership, read ACLs and revocation checks; shared-deployment SSO provisioning and live provider/browser acceptance remain open |
| `S-03`, `S-06` | Partial | Durable tenant/global authority epochs, scoped control/revocation, immutable policy and decision records, exact digest-bound one/two-person approval, one-use permit claim and budget settlement. Authenticated tenant policy/control/approval/audit endpoints; external tool/process kill and credential revocation, deployment-role/RLS and live audit acceptance remain open |
| `S-05` | Partial | Hard-cap reservation ledger for micro-USD, requests, steps and seconds; concurrency, replay, expiry and overrun tested on PostgreSQL. Native provider and tool runtime reserve/claim/settle via the real ledger and authority store. Owner-only monthly economics API/UI reconciles one goal account against its reservation rows, separates measured-flagged and conservative charges from unstarted/uncertain holds, and checks historical charter ACLs. Provider audit records pinned unit prices and conservative estimation basis. 21 budget/economics + 6 native runtime tests and 11 proxy tests passed; external invoice, total mission cost, attention/risk accounting, calibration and operational provisioning remain open |
| `V-05`–`V-07` | Partial | Immutable tenant/mission/plan-scoped CI baselines and inconclusive outcome reports, current owner/ACL and source provenance checks, delivery-ledger/outbox binding, disjoint post-milestone windows. Installed observer pins before execution and can close only the inconclusive state from its recorded audit receipt. Owner-only uncached API/UI exposes counts and reasons, no causal claim. Nine PostgreSQL tests, six proxy tests, typecheck/lint/build pass. The delivery milestone is internal, not deployment proof; no causal attribution, raw-object revalidation or independently deployed observer acceptance. See docs/runbooks/OUTCOME_OBSERVER.md |
| `E-02`–`E-04` | Partial | Durable immutable SemVer capability registry, owner/tenant/asset/charter authority, paired deterministic retry-policy lab experiment, held-out and distinct stress fixtures, human lab pilot, monitor quarantine and explicit prior-version rollback. Six PostgreSQL tests passed after migration 0016. Synthetic data-only lab and virtual timing; no actual cross-repository transfer, candidate extraction, production capability execution or VERIFIED promotion. See docs/runbooks/CAPABILITY_EVOLUTION.md |
| `M-08` | Partial | Durable one-use draft PR intent and exact permit/artifact/repository/branch/head pins. PostgreSQL and controlled HTTP tests (7 passed) cover a committed PR with dropped response, read-only reconciliation after restart, concurrent claim/replay, forged pins and authority revocation. Canonical verified-workspace commit and atomic base-check/head-create in a private disposable Git repo now verified (5/5 Git and PostgreSQL/S3/Docker/MockTransport tests). Production branch transport credentials, trusted delivery lifecycle gate, final settlement and external ref-race handling remain open. No live external writes. See packages/platform-core/PR_DELIVERY_INTEGRATION.md and LOCAL_GIT_DELIVERY_INTEGRATION.md |

The status above describes the implemented and locally verified scope, not completion of the broader story wording below or proof of production deployment.

Verification on 2026-11-27: migrations 0001 through 0006 applied to an isolated PostgreSQL 17 database; all 121 existing Python tests (including 21 PostgreSQL integration tests) passed, as did Ruff and the web typecheck, lint and production build. This is local regression evidence for the observer/world baseline, not evidence of V0 human evaluation, production deployment, or later stories.

### Verification checkpoint — implementation through `626f306`

- `uv run --no-sync pytest -q`: 574 passed, no skips or failures, with a disposable PostgreSQL database and the opt-in Docker fixture tests enabled. The suite emitted 28 non-failing dependency/collection warnings.
- `uv run --no-sync ruff check apps packages infra/migrations` and `git diff --check`: pass.
- `uv run --no-sync alembic -c infra/migrations/alembic.ini upgrade head` on a second empty disposable PostgreSQL database: migrations 0001–0011 applied. `alembic check`: no new upgrade operations detected.
- `pnpm typecheck:web`, `pnpm lint:web`, `pnpm build:web`: pass. `node --test tests/goal-proxy.test.mjs` in `apps/web`: 4 passed.
- The Docker tests exercised actual isolated benign containers and scoped cleanup; provider/DNS/TLS and identity-provider tests are controlled fixtures, not live third-party acceptance. No production migration, external write, mission execution or PR delivery was performed in this checkpoint.

### Outstanding coverage

The 69 backlog stories include 2 recorded as implemented for V0, 33 recorded as partial, and 34 without a verified implementation boundary in the table above. These are coverage statuses, not a percentage of engineering effort or completed acceptance. Partial rows retain their stated gaps. The following stories also require further implementation and/or evidence:

| Workstream | Additional open stories |
|---|---|
| G | G-05, G-06 |
| I | I-08–I-12 |
| O | O-05, O-07, O-08 |
| D | D-02, D-03, D-05–D-07 |
| M | M-03, M-06, M-08, M-11, M-12 (conditional on justification) |
| V | V-05–V-07 |
| E | E-01–E-06 |
| S | S-02, S-07–S-10 |

The critical execution path still requires a real bounded LLM tool loop, durable authority/approval resolution, brokered credentials, gateway enforcement at every actual tool, resource scheduling and recovery, repository patch/PR delivery, independent production verifier, and outcome observation. Keep write execution disabled until the security prerequisites are demonstrated. Live OIDC/browser login, real provider compatibility, V0 blind human evaluation, production deployment and the full architecture-wide acceptance/observability audit are not established by the local regression results. No acceptance criterion has been waived; this checkpoint is not a 100% completion claim.

## Workstream G — Goals / Organization

- `G-01 [P0]` Typed Goal contract, validate owner, scope, SLI và budget; test missing owner/metric.
- `G-02 [P0]` Goal state machine activate/degrade/suspend; test invalid transitions.
- `G-03 [P1]` Goal versioning, optimistic concurrency, audit.
- `G-04 [P1]` Goal dashboard with measurement freshness.
- `G-05 [P1]` Approval UI và conflict owner resolution.
- `G-06 [P2]` Goal graph, conflicts/depends_on edges, hierarchy.
- `G-07 [P2]` Goal charter periodic review và stale objectives alerts.

## Workstream I — Ingestion / World

- `I-01 [P0]` Read-only Git connector, minimal-scope credentials, idempotency.
- `I-02 [P0]` CI run ingest with signature checking and replay cursor.
- `I-03 [P0]` Event envelope và raw evidence object storage.
- `I-04 [P0]` Redaction pipeline and secret-scanning in logs.
- `I-05 [P1]` Asset catalog (repo, service, commit, branch, owner).
- `I-06 [P1]` Claim store (source, valid time, verification state).
- `I-07 [P1]` World snapshot query API and ACL-first.
- `I-08 [P1]` Data source lag/duplicate/schema drift dashboards.
- `I-09 [P2]` Static dependency extraction with provenance.
- `I-10 [P2]` OTel runtime topology and time-window reconciliation.
- `I-11 [P2]` Contradictory claim adjudication workflow.
- `I-12 [P2]` Multi-tenant indexing and erasure tests.

## Workstream O — Opportunities

- `O-01 [P0]` Rule-based CI failure clustering.
- `O-02 [P0]` Finding schema with hypotheses/evidence/alternatives.
- `O-03 [P1]` Opportunity object with Goal alignment, cost/risk bands.
- `O-04 [P1]` Dedup/cooldown/hysteresis suppression.
- `O-05 [P1]` Blind reviewer labeling UI and annotation log.
- `O-06 [P1]` Explicit `DO_NOTHING` recommendation and decision trace.
- `O-07 [P2]` Statistical anomalies and missing-telemetry detection.
- `O-08 [P2]` Causal testing suggestion and impact graph retrieval.

## Workstream D — Decision / Portfolio

- `D-01 [P0]` Eligibility check through policy PDP.
- `D-02 [P1]` Decision record with alternatives/uncertainty/versions.
- `D-03 [P1]` Greedy scheduler under quota, concurrency and repo locks.
- `D-04 [P1]` Atomic resource reservations and lease recovery.
- `D-05 [P1]` Escalation routing and human attention queue.
- `D-06 [P2]` Counterfactual replay, calibrated benefit/cost estimation.
- `D-07 [P2]` Portfolio fairness and starvation controls.

## Workstream M — Missions / Runtime

- `M-01 [P0]` Mission warrant and state machine, Pydantic schemas.
- `M-02 [P0]` Provider config/secret refs, connection/tool-call probe.
- `M-03 [P0]` Native LLM tool-loop with bounds and protocol trace.
- `M-04 [P0]` Tool Gateway policy PEP on every call.
- `M-05 [P0]` Sandbox runner isolation, TTL, resource limits.
- `M-06 [P1]` Read/search/apply_patch/git_diff tools with path validation.
- `M-07 [P1]` Approved test command registry and result parser.
- `M-08 [P1]` Patch/branch artifact and PR creation with idempotency.
- `M-09 [P1]` Checkpoint, retry, cancellation, external reconciliation.
- `M-10 [P1]` Repair attempt scheduler (maximum cycles; no-progress detection).
- `M-11 [P2]` Multi-agent topology choice and artifact handshake.
- `M-12 [P2]` Long-lived workflow migration to Temporal if justified.

## Workstream V — Verification / Outcome

- `V-01 [P0]` Independent test runner; required test count.
- `V-02 [P0]` Protected acceptance oracle outside agent workspace.
- `V-03 [P1]` Evidence artifact hashing and verifier identity.
- `V-04 [P1]` Verification trust tiers and mission state gates.
- `V-05 [P1]` Outcome observer as separate process with window/SLO.
- `V-06 [P2]` Canary/control cohorts and post-deploy measurement analysis.
- `V-07 [P2]` SLSA-inspired provenance/attestation chain.

## Workstream E — Evolution

- `E-01 [P1]` Candidate extraction from verified missions with source rights.
- `E-02 [P1]` Manifest/version/applicability for capabilities.
- `E-03 [P1]` Held-out experiment runner and simple-agent baseline.
- `E-04 [P2]` Negative transfer detection, quarantine and retirement.
- `E-05 [P2]` Model/workflow routing experiments under pinned environment.
- `E-06 [P2]` Rights-aware cross-project generalization.

## Workstream S — Security / Operations

- `S-01 [P0]` OIDC/SSO operator auth and per-repo ACL.
- `S-02 [P0]` Provider/Tool token broker, egress restrictions.
- `S-03 [P0]` Global and scoped kill switch, revocation.
- `S-04 [P0]` SSRF/path traversal/prompt injection regression tests.
- `S-05 [P0]` Budget hard limits and atomic reservation.
- `S-06 [P1]` Policy decision audit and approval digest binding.
- `S-07 [P1]` Outbox/inbox dedup + disaster replay tests.
- `S-08 [P1]` Structured traces/metrics/logs and operator dashboard.
- `S-09 [P2]` Security incident freeze/quarantine runbooks.
- `S-10 [P2]` Cross-project data erasure and IP audit.

## Dependency spine

`G-01 → I-01/I-02 → I-03/I-06 → O-01/O-02 → D-01/D-02 → M-01 → M-02/M-03 → M-04/M-05 → V-01/V-02 → M-08 → V-05 → E-01/E-03`.

**Security path chạy song song nhưng phải hoàn tất trước write:** `S-01/S-02/S-03/S-04/S-05`, không postpone dưới danh nghĩa MVP.

## Definition of Done áp cho từng story

- Code + migration + typed contract (nếu áp dụng).
- Unit/integration test có negative path.
- Log/metric hoặc audit event.
- Policy/threat model impacts được xem xét.
- README/runbook/ADR cập nhật.
- Repro command và evidence link từ CI.

## Cách phân sprint

- Sprint 1: source/goal/evidence skeleton và fixtures.
- Sprint 2: world/opportunity/shadow reviewer.
- Sprint 3: policy + sandbox + provider probe.
- Sprint 4: mission loop + verifier + PR delivery.
- Sprint 5: chaos, security, budget, manual operation.
- Sprint 6+: evolution held-out tests, outcome analysis và mở rộng có điều kiện.

Không đồng nhất 1 sprint với 1 tuần; lượng việc thực cần ước lượng qua codebase/experience thực tế.
