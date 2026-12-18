# Implementation evidence and gaps — 2026-11-27

This is a document-level traceability supplement to the original architecture,
not a replacement specification, a production release certificate, or a claim
of exhaustive implementation. Preserve the requirements, examples, risk
boundaries and acceptance gates in the source documents. The original 13
commits remain in history; later groups were tested and committed locally.
References to commit IDs identify evidence-bearing changes, not a guarantee
that all future deployments or configurations inherit the tested properties.

## Evidence anchors

The core Python services live under `packages/platform-core/src/aeo_platform`,
contracts under `packages/domain-contracts`, connector/ingestion code under
`packages/github-connector` and `apps/worker`, HTTP under `apps/api`, and the
browser/BFF under `apps/web`. PostgreSQL schema changes are in
`infra/migrations/versions`. The runbooks and package integration notes record
the exact fixture boundaries. For the individual 24 acceptance scenarios and
nonfunctional gates see [Acceptance matrix](04_Acceptance_Test_Matrix.md);
for implementation stories see [Engineering backlog](06_Engineering_Backlog.md).

| Implementation boundary | Evidence-bearing commits |
|---|---|
| CI measurement and goal health | `631d7b5`, `2143561` |
| Warrant, policy, approval, budget and mission/owner UI | `490f0c4`, `7819732` |
| Native runtime, provider registry, scheduler and mandatory lease | `6340554`, `f3a3608`, `39d3e0c`, `2932afd`, `daeea76` |
| Actual bounded Git workspace, S3 custody and protected Docker verifier | `dc771fb`, `0ff83a0`, `4f33386`, `8f23640` |
| Pinned CI baseline and inconclusive outcome | `6c1d7e0`, `054f612` |
| Versioned comparative capability lab | `2060fca` |
| Durable PR intent and private Git fixture delivery | `935bb2a`, `a0b4a47` |
| Installed single-slot native mission dispatch and CI discovery | `593d462`, `3178ee3` |
| Scoped exact budget accounting | `9f0cb7d` |
| Host-local durable sandbox custody | `5a4f754` |
| Observer identity, source quality and artifact review | `397b95e`, `401075f`, `42e160d` |
| Native safe-boundary custody and early denial audit | `7801ab7`, `e9109d7` |
| Installed hostile README scenario and fixture delivery settlement | `7995b51`, `2449e14` |

## Blueprint, product and foundation

| Original document | Implemented/verified boundary | Open or partial requirements |
|---|---|---|
| `AEO_COMPLETE_BLUEPRINT.md` | Actual narrow A-B-C loop, persistent governance, protected local execution, inconclusive follow-up, synthetic D evaluation. | Broad autonomous organization, all four capabilities on real projects, causal value and full deployment. The blueprint still describes the target. |
| `AEO_Living_World_3D_UX_Spec.md` | Real data-backed observer, goal, portfolio, mission ledger, governance, economics, source quality and evidence views. | Organization/project/mission 3D scene graph, event-to-twin stream, 3D inspector and accessibility/performance acceptance. Existing operational views are not a verified 3D twin. |
| `BRAND_AND_PRODUCT_DESIGN_V3.md` | Working data-driven control and evidence pages, explicit unavailable/empty states, exact artifact review. | Complete design system alignment, integrated six-screen interaction journeys, responsive visual audit and human usability testing. |
| `01_Foundation/01_Executive_Thesis.md` | Typed goal/evidence/decision boundaries, non-action and revocation behavior; bounded local capability evaluation. | Comparative value and economic/organizational claims require real experimental results. |
| `01_Foundation/02_First_Principles.md` | Fail-closed typed authority, current epoch/lease/permit checks, independent fixture oracle, evidence pins, conservative accounting. | Verify every invariant across all data paths, deployments, temporal semantics and learning; no proof from merely satisfying selected tests. |
| `01_Foundation/03_Open_Questions_ADRs.md` | Narrow choices in code: modular monolith, PG+object storage, explicit native API, local Docker, typed policy. | ADR hypotheses, alternative evaluation, operator signoff and deployment-specific risk decisions. |

## Operating system and intelligence

| Original document | Implemented/verified boundary | Open or partial requirements |
|---|---|---|
| `02_Operating_System/01_Goal_OS.md` | Versioned charter, owner/lifecycle, exact measurement bindings, fresh CI evidence, typed numeric guardrail, health and permission fences. | Full goal graph, conflict arbitration by owner, broad metrics and goal-to-mission decomposition. Legacy descriptive safeguards remain unverified; branch-only activation/write fails closed. |
| `02_Operating_System/02_Goal_Economics.md` | PG account/hold/settlement consistency, monthly scoped UI, exact amounts, provider estimate basis, unreconciled and overrun states. | Calibrated expected value, attention/risk/opportunity cost, external billing and complete cost per causal outcome. |
| `02_Operating_System/03_Organization_Constitution.md` | Tenant/member/owner/approver checks, explicit warrant, dual approval, revocation and no model-derived authority. | Full RACI and responsibility cycles, conflict adjudication, independently provisioned deployed roles. |
| `03_Intelligence/01_World_Model.md` | Repository observation/claim projection; separate signed source/claim/attempt history service and HMAC route tests. | Amended 0018 validation blocked; reconcile both world projections, complete ontology/relations, bitemporal as-of query, freshness decay, source completeness and owner adjudication. |
| `03_Intelligence/02_Ingestion_and_Observability.md` | Actual bounded GitHub polling and S3 observations, cursor receipt reconciliation, dedup, source quality API and scoped lag statistics. | Live webhook and other sources, measured upstream loss/parse error/redaction coverage, retention and source SLA. |
| `03_Intelligence/03_Opportunity_Discovery.md` | CI symptom threshold/hysteresis/cooldown, latest run/attempt reconciliation, evidence links, conservative R0 investigation, non-action audit. | Generic multi-source candidates, competing hypothesis ledger, incident correlation and annotated precision/recall evidence. |
| `03_Intelligence/04_Causal_and_Impact_Analysis.md` | Conflicting evidence is not truth; low-confidence actions remain investigative; outcomes cannot assert causation without evidence. | Causal hypothesis/impact graph, intervention readiness, historical replay, time-varying confounders and calibration. |

## Decisions, missions and production

| Original document | Implemented/verified boundary | Open or partial requirements |
|---|---|---|
| `04_Decisions/01_Decision_Intelligence.md` | Durable decisions and alternatives/dispositions, bounded resource and scope checks, risk-dependent denial/approval. | Full decision taxonomy, uncertainty decomposition, VOI, falsifiability, human quality comparison and overrides with causal evaluation. |
| `04_Decisions/02_Portfolio_Scheduler.md` | Actual concurrent PG repo exclusion, deterministic allocation, resource/budget constraints, leases/fences and owner attention. | Distributed resource graph, fairness/starvation measurement, preemption with physical stop proof, simulation/throughput experiments. |
| `04_Decisions/03_Autonomy_Graduation.md` | Explicit owner policy/warrant, risk/autonomy bounds, fail-closed revocation and local capability promotion gates. | Evidence-driven autonomy graduation/decay, calibrated blast-radius budget and per-project quality/time metrics. No automatic escalation implemented. |
| `05_Missions/01_Mission_Protocol.md` | Versioned contract, state/transition ledger, scoped authorization, local prepare/execute/verify, immutable artifact custody, cancellation fence, inconclusive outcome and observed private Git/PR fixture delivery settlement. | General DAG/task types, production delivery settlement, durable long-horizon continuation, compensation and independent finalization. |
| `05_Missions/02_Dynamic_Organization.md` | Bounded single-slot dispatcher, independent logical verifier identity and artifact handshake. | Organization compiler, role allocation/topology upgrades, general parallel teams, physical process isolation and comparative topology evidence. |
| `05_Missions/03_Long_Horizon_Reliability.md` | Version/lease CAS, snapshot/checkpoint verification, PR intent/reconciliation, sandbox custody before create/start and scoped reaper; bounded per-step native transcript and snapshot custody, read-only reload under original live authority and rejection of corrupt/foreign/in-flight state. | True process-kill-at-step recovery, resumed tool dialogue, host inventory, unknown effects, independently proven physical stop/release, saga compensation and partition experiments. |
| `06_Production/01_OpenAI_Compatible_Runtime.md` | Native typed HTTP loop, provider probe and immutable profile/grant, bounded tool gateway, live checks, egress and pinned image/sandbox. | Live approved provider/model catalog and compatibility, controlled fallback, complete retrieval/context engine and production resource measurements. |
| `06_Production/02_Generative_Product_Line.md` | Narrow existing-repo repair, typed intent/contract, bounded deterministic Git and protected verification. | Clarification compiler for ambiguous product requirements, new product generation/composition, reusable product blueprints, migration/dependency rollout and general domain acceptance. |
| `06_Production/03_Independent_Verification.md` | Protected Docker oracle checks actual canonical artifacts, strict positive report counts, immutable checkpoint/report pins, exact review; inconclusive report never certifies improvement. | Independently isolated production verifier roles, other frameworks/oracles, live deployment, causal counterfactuals and complete promotion evaluation. |

## Evolution and governance

| Original document | Implemented/verified boundary | Open or partial requirements |
|---|---|---|
| `07_Evolution/01_Organizational_Memory.md` | Typed observations, scoped evidence/mission history, immutable lab evidence/version pins. | General memory write/retrieval discipline, provenance and contamination filtering, permission-aware cross-project transfer, retirement/deletion and utility metrics. |
| `07_Evolution/02_Capability_Evolution.md` | Durable capability versions, evaluation/promotion pins, quarantine/rollback on deterministic held-out retry task. | Actual extraction from accepted missions, applicability/exclusion matching and reuse across real projects, human promotion review and production rollback. |
| `07_Evolution/03_Evolution_Lab.md` | Real PG lab records and independent deterministic runner compare baseline 9/12 with candidate 12/12; regression/forgery/evidence-loss guards. | Representative held-out projects, model/budget-controlled experiments, independent execution in deployed roles, preregistered statistical analysis. |
| `07_Evolution/04_Counterfactuals_and_Learning_Errors.md` | Recorded non-actions, immutable decision/evaluation evidence, explicit inconclusive state. | Full historical decision replay without future leakage, learning from non-action/incident, causal control cohorts and falsification/learning budget. |
| `08_Governance/01_Policy_Engine.md` | Policy evaluated outside model; current tenant/goal/epoch/lease/warrant/binding/permit, budget and dual approval, durable audit and revoke. | Complete tool coverage, deployed policy service isolation, external credential broker revoke and all negative security scenarios. |
| `08_Governance/02_Security_Privacy_Supply_Chain.md` | Tenant-scoped queries, egress/SSRF checks, synthetic mounted credentials, no-network bounded non-root Docker, immutable evidence pins, exact artifact review. | Independently isolated hostile execution, deployment RLS/least privilege, secret rotation, retention/erasure, SBOM/supply-chain signing and real operational security exercise. |
| `08_Governance/03_Threat_Model.md` | Negative tests for injected tool proposals, traversal, authority revocation, stale/forged approvals, object swap, duplicate external effects and unauthorized reads; installed hostile README episode with actual operation denial audit and independent verification of a safe repair. | Complete threat inventory validation, live-provider red-team campaign, incident recovery/disaster drills, measured residual risk and security alerts. |

## Platform, research and acceptance

| Original document | Implemented/verified boundary | Open or partial requirements |
|---|---|---|
| `09_Platform/01_Reference_Architecture.md` | Modular control/data/trust boundaries with actual API/worker/web, PG/S3/Docker local fixture. | Independently provisioned production deployment, scale/load evidence, credential/network trust separation. |
| `09_Platform/02_Data_Model_Schema.md` | Verified migrations through 0017 and earlier 0018 revision, scoped version/ledger/lease/decision/checkpoint/outbox/receipt data; transaction/immutability constraints. | Final amended 0018 migration blocked; other canonical entities, RLS/deployment roles, retention and backup/restore. Do not certify schema from ORM declarations alone. |
| `09_Platform/03_Event_Contracts_APIs.md` | Actual API routes and BFF, transaction/outbox/version CAS, exact idempotency/PR intent, bounded signed event parser. | All event consumers, deployed stream/replay and final signed schema acceptance, external provider/remote delivery, API lifecycle compatibility. |
| `09_Platform/04_Observability_SRE.md` | Source quality/lag/duplicate metrics, scoped audit/ledger/health/economics UI, bounded failures and runbooks. | Distributed tracing/SLO baselines, alerts/error budgets, capacity/security metrics, restore and incident exercises. |
| `09_Platform/05_Model_Management.md` | Durable provider profiles/probes/grants, endpoint/DNS/credential checks, cost estimate provenance and conservative 429 handling. | Live interoperability, model drift, measured provider costs, controlled multi-model routing and durable recovery. |
| `10_Implementation/01_Research_Program.md` | Narrow E1 CI observer, deterministic decision/runtime/evolution/outcome fixtures. | All preregistered research stages with representative benchmark, same-model baselines and credible statistical/human evaluation. |
| `10_Implementation/02_MVP_Architecture.md` | Actual V0 observer and substantial local V1 bounded mission path through READY_TO_DELIVER, local Git/controlled PR and inconclusive follow-up. | Entire real production V1 gate, live integration, deployment and causal value. |
| `10_Implementation/03_Roadmap_and_Team.md` | Independent local implementation/verification commits and evidence records. | Roadmap gates remain outcome-based; staffing, operational budgets and real phase exits are not established by commit count. |
| `10_Implementation/04_Acceptance_Test_Matrix.md` | Section 6 records all 24 scenario IDs and the nonfunctional evidence/gaps. | Open, partial and blocked entries remain mandatory acceptance work. |
| `10_Implementation/05_End_to_End_Casebook.md` | A: bounded CI symptom discovery and local repair; B: inconclusive CI telemetry; D: synthetic comparative retry lab; E: policy/egress/path negative tests. | A actual CI image/concurrency investigation and complete PR/outcome; B real checkout rollout/countermetric/rollback; C full coupon clarification/product flow; D real cross-language timezone capability transfer; E entire hostile README scenario. None of the five illustrative cases is certified end-to-end in production. |
| `10_Implementation/06_Engineering_Backlog.md` | Per-story current status and tested change notes. | Partial entries and all requirements not yet evidenced remain open; do not infer completion from isolated implementation. |
| `11_Appendices/01_Glossary.md` | Use the distinctions between observation, claim, finding, decision, permit, artifact, verification and outcome in implemented contracts. | Terminology is not executable acceptance; preserve all semantic distinctions in new work. |
| `11_Appendices/02_Failure_Atlas.md` | Relevant negative fixtures cover epistemic conflicts, non-action, authority/budget failure, fake success, corrupt artifacts, regression, duplicate effects. | Comprehensive mapping of every failure to recovery/alert/runbook and live chaos/security evidence. |
| `11_Appendices/03_References.md` | Existing source/reference document preserved. | External sources and assumptions require independent validation for production decisions; not a passing test suite. |

### Examples and document inventory

The four original YAML examples (goal checkout, opportunity CI, mission CI
bugfix and timezone capability) and policy rules remain illustrative. Typed
runtime contracts and local tests are not evidence that all sample workflows
can run as-is. In particular, do not execute example policy logic or assume
any sample credential or production authority. The README and manifest retain
the original document inventory/provenance; original snapshot hashes must not
be confused with current hashes of documents subsequently annotated. The new
evidence supplement is additive.

## Current validation limitations and work order

1. Final 0018 is an uncommitted group. Earlier revision applied and five
   PG service tests passed; after strengthening exact source FK and cursor
   guards, fresh database provisioning was blocked by the tool safety gate.
   Seven final PG tests are collected, not passed. Four fail-closed HTTP/
   installation tests are passing. Do not bypass, repeat or delegate the
   blocked operation; use a properly authorized verification environment
   before committing this schema group.
2. Highest-priority mission gaps are safe exact-step restart, independently
   attested physical stop/release, production delivery authorization/settlement and
   compensation. Local Docker cleanup and controlled remote reconciliation
   must not be treated as complete production recovery.
3. Broader world/causal/decision, goal conflicts, topology/product generation,
   memory/capability reuse and live outcome remain independent implementation
   work. Keep unsupported action classes denied rather than adding placeholders
   that report success.
4. Complete operational security and UX acceptance, including independent
   roles/credentials, privacy/retention, supply chain, backup/restore, SLO,
   red-team exercises, authenticated browser journey and 3D twin.

At the `401075f` checkpoint, 836 selected Python tests passed in 447.67s
(1,572 warnings), excluding the seven final world integration tests.
`42e160d` subsequently passed its own extended actual local delivery
integration and seven review presentation tests; 19 proxy tests and frontend
typecheck/lint/build passed. The aggregate result predates that last group.
Ruff lint passed at the aggregate checkpoint; 22 files did not meet the
format check. This is not a completely clean global quality report.

The next verified group (`7801ab7`, `e9109d7`, `7995b51`, `2449e14`)
adds installed per-step custody, early denial audit, hostile README regression
and private fixture delivery lifecycle/settlement. The focused suite passed
73 tests; the combined actual mission/delivery suite passed 19 tests without
skips in 309.74 seconds (1,673 SQLAlchemy warnings). See the updated
[acceptance matrix](04_Acceptance_Test_Matrix.md) for the exact selection and
the controlled HTTP boundary. See
`packages/platform-core/RUNTIME_BOUNDARY_INTEGRATION.md`,
`docs/runbooks/CASEBOOK_E.md` and
`packages/platform-core/LOCAL_GIT_DELIVERY_INTEGRATION.md` for implementation
details and limits. A03 now has verified local scenario evidence; M01 remains
partial because the loader is not a replacement executor or resume grant.

**Release status: ITERATE.** No production push, deployment, real external PR,
credential use or modification of user data was authorized or performed as
part of this verification. There is no defensible percentage implying all
architecture requirements are complete.
