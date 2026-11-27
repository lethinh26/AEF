import hashlib
from collections.abc import Iterable
from datetime import datetime, timedelta
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import structlog
from aeo_contracts.discovery import (
    ClusterDecision,
    DiscoveryDecision,
    FindingAssessment,
    InvestigationDecision,
    OpportunityAssessment,
)
from aeo_contracts.events import EventEnvelope
from aeo_platform.authority import database_clock
from aeo_platform.db import get_session_factory
from aeo_platform.models import (
    Asset,
    AuditEvent,
    Finding,
    Job,
    Observation,
    Opportunity,
    OpportunityEvidence,
    Organization,
    SourceConnection,
)
from aeo_platform.outbox import append_event
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.dialects.postgresql import insert

from aeo_worker.ci_discovery import (
    MAX_DISCOVERY_CLUSTERS,
    MAX_DISCOVERY_OBSERVATIONS,
    MAX_EXISTING_FINDINGS,
    CIFailureCluster,
    analyze_ci_observations,
    input_digest,
)
from aeo_worker.leases import JobLease, assert_job_lease

logger = structlog.get_logger(__name__)
CI_FAILURE_WINDOW = timedelta(days=7)
MINIMUM_REPEATED_FAILURES = 3
SUSTAINED_FAILURES = 2
REOPEN_COOLDOWN = timedelta(hours=24)
LOW_CAUSAL_CONFIDENCE = 0.25


def build_ci_failure_clusters(
    observations: Iterable[Observation],
    *,
    minimum_failures: int = MINIMUM_REPEATED_FAILURES,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
) -> list[CIFailureCluster]:
    analysis = analyze_ci_observations(
        observations,
        minimum_failures=minimum_failures,
        window_start=window_start,
        window_end=window_end,
    )
    return list(analysis.clusters) if analysis.complete else []


def _fingerprint(asset_id: UUID, workflow_name: str) -> str:
    workflow_digest = hashlib.sha256(workflow_name.casefold().encode("utf-8")).hexdigest()[:20]
    return f"ci-failure-cluster:{asset_id}:{workflow_digest}"


def ci_failure_severity(failure_count: int) -> str:
    return "high" if failure_count >= 10 else "medium"


def ci_failure_score(failure_count: int) -> float:
    return min(100.0, 40.0 + (failure_count * 5.0))


def _evidence_id(opportunity_id: UUID, observation_id: UUID) -> UUID:
    return uuid5(NAMESPACE_URL, f"aeo:opportunity-evidence:{opportunity_id}:{observation_id}")


async def _new_logical_failure(session, *, opportunity, cluster):
    # Reopening requires a genuinely new run after expiry, not a new snapshot
    # or attempt of a run already linked to this opportunity. Query only the
    # bounded candidate IDs, not the entire historical evidence population.
    recent = {
        item.source_event_id.split(":", 3)[1]
        for item in cluster.observations
        if item.occurred_at > opportunity.updated_at
    }
    if not recent:
        return False
    run_key = func.split_part(Observation.source_event_id, ":", 2)
    seen = set(
        await session.scalars(
            select(run_key)
            .distinct()
            .join(
                OpportunityEvidence,
                (OpportunityEvidence.tenant_id == Observation.tenant_id)
                & (OpportunityEvidence.observation_id == Observation.id),
            )
            .where(
                OpportunityEvidence.tenant_id == opportunity.tenant_id,
                OpportunityEvidence.opportunity_id == opportunity.id,
                Observation.asset_id == cluster.asset_id,
                Observation.source_key == cluster.observations[0].source_key,
                Observation.event_type == "github.workflow_run.observed",
                run_key.in_(sorted(recent)),
            )
        )
    )
    return bool(recent - seen)


def _record_decision(
    session,
    tenant_id,
    source_id,
    now,
    *,
    rationale,
    observations=(),
    scan_status="evaluated",
    analysis=None,
    changed=(),
    cluster_decisions=(),
):
    decision = DiscoveryDecision(
        source_id=source_id,
        decided_at=now,
        review_by=now + timedelta(days=1),
        selected_action="GATHER_EVIDENCE" if changed else "DO_NOTHING",
        rationale=rationale,
        input_observation_digest=analysis.input_digest if analysis else input_digest(observations),
        observation_count=len(observations),
        changed_opportunity_ids=tuple(changed),
        excluded_actions=("code_change", "branch_creation", "pull_request", "deployment"),
        scan_status=scan_status,
        dedup_report=analysis.report if analysis else None,
        cluster_decisions=tuple(cluster_decisions),
    )
    session.add(
        AuditEvent(
            id=uuid4(),
            tenant_id=tenant_id,
            actor="service:opportunity-engine",
            action="discovery.decided",
            resource_type="source_connection",
            resource_id=str(source_id),
            outcome="success" if scan_status == "evaluated" else "skipped",
            correlation_id=source_id,
            details=decision.model_dump(mode="json"),
        )
    )


async def handle_github_opportunity_analysis(payload: dict, lease: JobLease | None = None) -> None:
    source_id = UUID(payload["source_connection_id"])
    factory = get_session_factory()
    async with factory() as session:
        async with session.begin():
            await assert_job_lease(session, lease)
            source = await session.scalar(
                select(SourceConnection).where(SourceConnection.id == source_id)
            )
            if source is None:
                raise ValueError("GitHub source connection does not exist")
            tenant_id, asset_id = source.tenant_id, source.asset_id
            if lease is not None:
                job = await session.get(Job, lease.job_id)
                if (
                    job is None
                    or job.tenant_id != tenant_id
                    or job.job_type != "opportunity.analyze_github"
                    or job.payload.get("source_connection_id") != str(source_id)
                ):
                    raise ValueError("Discovery job source binding mismatch")
            # Asset-first lock order matches poll materialization and prevents
            # concurrent discovery from duplicating candidates for this asset.
            asset = await session.scalar(
                select(Asset)
                .where(Asset.tenant_id == tenant_id, Asset.id == asset_id)
                .with_for_update()
            )
            source = await session.scalar(
                select(SourceConnection)
                .where(
                    SourceConnection.id == source_id,
                    SourceConnection.tenant_id == tenant_id,
                    SourceConnection.asset_id == asset_id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if source is None or asset is None:
                raise ValueError("Discovery source binding changed")
            repository = source.external_id
            now = await database_clock(session)
            window_start = now - CI_FAILURE_WINDOW
            active_tenant = await session.scalar(
                select(Organization.id).where(
                    Organization.id == tenant_id, Organization.status == "active"
                )
            )
            if (
                active_tenant is None
                or source.provider != "github"
                or source.access_mode != "read_only"
                or source.status != "active"
                or source.sync_status == "failed"
                or source.last_error_code is not None
                or asset.status != "active"
                or asset.asset_type != "repository"
                or source.canonical_url != f"https://github.com/{repository}"
                or asset.canonical_ref != source.canonical_url
            ):
                _record_decision(
                    session,
                    tenant_id,
                    source_id,
                    now,
                    scan_status="unavailable",
                    rationale="Inactive or mismatched source scope; no candidate reconciliation.",
                )
                return
            observations = list(
                await session.scalars(
                    select(Observation)
                    .where(
                        Observation.tenant_id == tenant_id,
                        Observation.asset_id == source.asset_id,
                        Observation.source_key == f"github:{repository}",
                        Observation.event_type == "github.workflow_run.observed",
                        or_(
                            Observation.occurred_at >= window_start,
                            and_(
                                Observation.occurred_at.is_(None),
                                Observation.observed_at >= window_start,
                            ),
                        ),
                    )
                    .order_by(Observation.occurred_at.desc().nulls_last(), Observation.id)
                    .limit(MAX_DISCOVERY_OBSERVATIONS + 1)
                )
            )
            if len(observations) > MAX_DISCOVERY_OBSERVATIONS:
                _record_decision(
                    session,
                    tenant_id,
                    source_id,
                    now,
                    observations=observations,
                    scan_status="bounded",
                    rationale="Observation limit exceeded; no partial reconciliation.",
                )
                return
            analysis = analyze_ci_observations(
                observations,
                minimum_failures=SUSTAINED_FAILURES,
                window_start=window_start,
                window_end=now,
            )
            if not analysis.complete:
                _record_decision(
                    session,
                    tenant_id,
                    source_id,
                    now,
                    observations=observations,
                    analysis=analysis,
                    scan_status="incomplete",
                    rationale="Invalid or contradictory CI heads; no candidate reconciliation.",
                )
                return
            clusters = analysis.clusters
            existing_findings = list(
                await session.scalars(
                    select(Finding)
                    .where(
                        Finding.tenant_id == tenant_id,
                        Finding.finding_type == "recurring_ci_failure",
                        Finding.fingerprint.like(f"ci-failure-cluster:{source.asset_id}:%"),
                    )
                    .order_by(Finding.id)
                    .limit(MAX_EXISTING_FINDINGS + 1)
                )
            )
            if (
                len(clusters) > MAX_DISCOVERY_CLUSTERS
                or len(existing_findings) > MAX_EXISTING_FINDINGS
            ):
                _record_decision(
                    session,
                    tenant_id,
                    source_id,
                    now,
                    observations=observations,
                    analysis=analysis,
                    scan_status="bounded",
                    rationale="Candidate or finding limit exceeded; no partial reconciliation.",
                )
                return
            changed_opportunities = []
            cluster_decisions = []
            expiry_reasons = {}
            scanned_ids = {observation.id for observation in observations}

            active_fingerprints = {
                _fingerprint(cluster.asset_id, cluster.workflow_name) for cluster in clusters
            }

            for cluster in clusters:
                count = len(cluster.observations)
                branch_count = len(cluster.branches)
                fingerprint = _fingerprint(cluster.asset_id, cluster.workflow_name)
                finding_id = uuid5(NAMESPACE_URL, f"aeo:finding:{tenant_id}:{fingerprint}")
                opportunity_id = uuid5(NAMESPACE_URL, f"aeo:opportunity:{tenant_id}:{fingerprint}")
                severity = ci_failure_severity(count)
                risk_decision = InvestigationDecision(signal_severity=severity)

                def record_cluster(
                    disposition,
                    *,
                    fingerprint=fingerprint,
                    opportunity_id=opportunity_id,
                    count=count,
                    risk_decision=risk_decision,
                ):
                    cluster_decisions.append(
                        ClusterDecision(
                            fingerprint=fingerprint,
                            opportunity_id=opportunity_id,
                            distinct_failed_runs=count,
                            decision=risk_decision,
                            disposition=disposition,
                        )
                    )

                existing = await session.scalar(
                    select(Opportunity)
                    .where(
                        Opportunity.tenant_id == tenant_id,
                        Opportunity.id == opportunity_id,
                    )
                    .with_for_update()
                )
                if existing is not None and existing.status not in ("proposed", "expired"):
                    record_cluster("human_triage_retained")
                    continue
                if count < MINIMUM_REPEATED_FAILURES and (
                    existing is None or existing.status != "proposed"
                ):
                    record_cluster("below_activation_threshold")
                    continue
                refs = tuple(
                    sorted((observation.id for observation in cluster.observations), key=str)
                )
                signal_digest = cluster.signal_digest
                previous = (
                    OpportunityAssessment.model_validate(existing.assessment)
                    if existing is not None and existing.assessment
                    else None
                )
                if existing is not None and existing.status == "expired":
                    if (
                        now - existing.updated_at < REOPEN_COOLDOWN
                        or previous is None
                        or not await _new_logical_failure(
                            session, opportunity=existing, cluster=cluster
                        )
                    ):
                        record_cluster("cooldown_or_no_new_evidence")
                        continue
                if existing is not None and existing.status == "proposed" and previous:
                    if previous.expiry <= now:
                        # Expiry is not silently renewed by a repeated scan.
                        active_fingerprints.discard(fingerprint)
                        expiry_reasons[fingerprint] = "assessment_expired"
                        record_cluster("assessment_expired")
                        continue
                    if (
                        previous.signal_digest == signal_digest
                        and set(previous.evidence_refs) <= scanned_ids
                        and previous.decision == risk_decision
                    ):
                        record_cluster("unchanged")
                        continue
                finding_assessment = FindingAssessment(
                    observation_ids=refs,
                    hypothesis="Code regression may explain repeated workflow failures.",
                    alternatives=("Flaky tests", "Dependency or runner instability"),
                    confidence_band="low",
                    disconfirming_tests=(
                        "Compare failing and known-good runs on the same commit.",
                        "Compare dependency locks and runner versions.",
                    ),
                )
                assessment = OpportunityAssessment(
                    finding_ids=(finding_id,),
                    asset_scope=(cluster.asset_id,),
                    expected_outcome="Collect enough evidence to distinguish competing causes.",
                    negative_outcomes_to_watch=(
                        "Unnecessary code changes",
                        "Repeated false alerts",
                    ),
                    why_now=f"{count} distinct failed runs in the rolling seven-day window.",
                    evidence_refs=refs,
                    missing_evidence=(
                        "Redacted job logs",
                        "Test reports",
                        "Known-good comparison run",
                    ),
                    assumptions=(
                        "Failure metadata describes repetition, not causation.",
                        "No confirmed goal alignment or authorized write action.",
                    ),
                    review_by=previous.review_by
                    if previous and existing.status == "proposed"
                    else now + timedelta(days=1),
                    expiry=previous.expiry
                    if previous and existing.status == "proposed"
                    else now + timedelta(days=7),
                    dedup_key=fingerprint,
                    decision=risk_decision,
                    signal_digest=signal_digest,
                )
                finding_title = f"Recurring CI failures: {cluster.workflow_name}"[:300]
                finding_summary = (
                    f"Observed {count} failed workflow runs in the last 7 days across "
                    f"{branch_count} branch(es) in {repository}. This is a repeated-failure "
                    "signal, not a root-cause determination."
                )
                opportunity_title = f"Investigate recurring CI failures in {cluster.workflow_name}"[
                    :300
                ]
                opportunity_description = (
                    f"Why now: {count} failed runs were observed within seven days across "
                    f"{branch_count} branch(es). The evidence establishes repetition only; "
                    "it does not establish why the workflow failed.\n\n"
                    "Recommended next step: perform a read-only investigation by comparing "
                    "failed run metadata and commit timelines. Do not make "
                    "code changes or create a branch from this opportunity.\n\n"
                    "Competing hypotheses: flaky tests; dependency or runner/environment "
                    "instability; a genuine code regression. Missing evidence: redacted job "
                    "logs, test reports and a known-good comparison run."
                )
                score = ci_failure_score(count)

                await session.execute(
                    insert(Finding)
                    .values(
                        id=finding_id,
                        tenant_id=tenant_id,
                        finding_type="recurring_ci_failure",
                        fingerprint=fingerprint,
                        title=finding_title,
                        summary=finding_summary,
                        severity=severity,
                        confidence=LOW_CAUSAL_CONFIDENCE,
                        assessment=finding_assessment.model_dump(mode="json"),
                        status="proposed",
                        first_seen_at=cluster.first_seen_at,
                        last_seen_at=cluster.last_seen_at,
                    )
                    .on_conflict_do_update(
                        index_elements=["tenant_id", "fingerprint"],
                        set_={
                            "title": finding_title,
                            "summary": finding_summary,
                            "severity": severity,
                            "confidence": LOW_CAUSAL_CONFIDENCE,
                            "assessment": finding_assessment.model_dump(mode="json"),
                            "first_seen_at": func.least(
                                Finding.first_seen_at, cluster.first_seen_at
                            ),
                            "last_seen_at": func.greatest(
                                Finding.last_seen_at, cluster.last_seen_at
                            ),
                            "status": case(
                                (Finding.status == "expired", "proposed"),
                                else_=Finding.status,
                            ),
                        },
                    )
                )
                row_version = 1 if existing is None else existing.row_version + 1
                await session.execute(
                    insert(Opportunity)
                    .values(
                        id=opportunity_id,
                        tenant_id=tenant_id,
                        title=opportunity_title,
                        description=opportunity_description,
                        status="proposed",
                        score=score,
                        risk_class="R0",
                        assessment=assessment.model_dump(mode="json"),
                        row_version=row_version,
                    )
                    .on_conflict_do_update(
                        index_elements=["id"],
                        set_={
                            "title": opportunity_title,
                            "description": opportunity_description,
                            "score": score,
                            "risk_class": "R0",
                            "updated_at": now,
                            "assessment": assessment.model_dump(mode="json"),
                            "row_version": row_version,
                            "status": case(
                                (Opportunity.status == "expired", "proposed"),
                                else_=Opportunity.status,
                            ),
                        },
                    )
                )
                changed_opportunities.append(opportunity_id)
                record_cluster("generated")

                evidence_rows = [
                    {
                        "id": _evidence_id(opportunity_id, observation.id),
                        "tenant_id": tenant_id,
                        "opportunity_id": opportunity_id,
                        "finding_id": finding_id,
                        "observation_id": observation.id,
                    }
                    for observation in cluster.observations
                ]
                await session.execute(
                    insert(OpportunityEvidence)
                    .values(evidence_rows)
                    .on_conflict_do_nothing(index_elements=["id"])
                )
                await append_event(
                    session,
                    EventEnvelope(
                        event_id=uuid4(),
                        event_type=(
                            "opportunity.proposed"
                            if existing is None or existing.status == "expired"
                            else "opportunity.updated"
                        ),
                        event_version=1,
                        aggregate_type="opportunity",
                        aggregate_id=opportunity_id,
                        aggregate_version=row_version,
                        tenant_id=tenant_id,
                        occurred_at=cluster.last_seen_at,
                        observed_at=now,
                        actor="service:opportunity-engine",
                        correlation_id=opportunity_id,
                        payload={
                            "finding_id": str(finding_id),
                            "repository": repository,
                            "finding_type": "recurring_ci_failure",
                            "workflow": cluster.workflow_name,
                            "failed_runs": count,
                            "branches": branch_count,
                            "assessment": assessment.model_dump(mode="json"),
                        },
                    ),
                )
                session.add(
                    AuditEvent(
                        id=uuid4(),
                        tenant_id=tenant_id,
                        actor="service:opportunity-engine",
                        action="opportunity.generated",
                        resource_type="opportunity",
                        resource_id=str(opportunity_id),
                        outcome="success",
                        correlation_id=uuid4(),
                        details={
                            "repository": repository,
                            "finding_type": "recurring_ci_failure",
                            "workflow": cluster.workflow_name,
                            "failed_runs": count,
                            "branches": branch_count,
                            "window_days": 7,
                            "generation_mode": "deterministic_rule",
                            "decision": risk_decision.model_dump(mode="json"),
                        },
                    )
                )

            for finding in existing_findings:
                if finding.fingerprint in active_fingerprints:
                    continue
                expiry_reason = expiry_reasons.get(
                    finding.fingerprint, "failure_threshold_no_longer_met_in_rolling_window"
                )
                if finding.status == "proposed":
                    finding.status = "expired"

                related_opportunities = await session.scalars(
                    select(Opportunity)
                    .where(
                        Opportunity.tenant_id == tenant_id,
                        Opportunity.id
                        == uuid5(
                            NAMESPACE_URL, f"aeo:opportunity:{tenant_id}:{finding.fingerprint}"
                        ),
                    )
                    .with_for_update(of=Opportunity)
                )
                for opportunity in related_opportunities.unique():
                    if opportunity.status != "proposed":
                        continue
                    opportunity.status = "expired"
                    opportunity.row_version += 1
                    opportunity.updated_at = now
                    await append_event(
                        session,
                        EventEnvelope(
                            event_id=uuid4(),
                            event_type="opportunity.expired",
                            event_version=1,
                            aggregate_type="opportunity",
                            aggregate_id=opportunity.id,
                            aggregate_version=opportunity.row_version,
                            tenant_id=tenant_id,
                            occurred_at=now,
                            observed_at=now,
                            actor="service:opportunity-engine",
                            correlation_id=opportunity.id,
                            payload={
                                "finding_id": str(finding.id),
                                "repository": repository,
                                "reason": expiry_reason,
                            },
                        ),
                    )

                    session.add(
                        AuditEvent(
                            id=uuid4(),
                            tenant_id=tenant_id,
                            actor="service:opportunity-engine",
                            action="opportunity.expired",
                            resource_type="opportunity",
                            resource_id=str(opportunity.id),
                            outcome="success",
                            correlation_id=uuid4(),
                            details={
                                "repository": repository,
                                "finding_type": "recurring_ci_failure",
                                "fingerprint": finding.fingerprint,
                                "reason": expiry_reason,
                                "window_days": 7,
                            },
                        )
                    )

            _record_decision(
                session,
                tenant_id,
                source_id,
                now,
                observations=observations,
                analysis=analysis,
                changed=changed_opportunities,
                cluster_decisions=cluster_decisions,
                rationale=(
                    "New or changed failure evidence merits read-only investigation."
                    if changed_opportunities
                    else "No newly eligible candidate; thresholds, review decisions and cooldown retained."
                ),
            )

    logger.info(
        "github_opportunity_analysis_completed",
        repository=repository,
        clusters=len(clusters),
        candidates=sum(len(cluster.observations) for cluster in clusters),
    )
