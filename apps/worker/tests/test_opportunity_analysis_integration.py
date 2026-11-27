"""Opt-in disposable PostgreSQL verification of the normalized CI opportunity engine."""

import asyncio
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from aeo_contracts.discovery import DiscoveryDecision, OpportunityAssessment
from aeo_github.normalize import normalize_workflow_run
from aeo_platform.models import (
    Asset,
    AuditEvent,
    Finding,
    Job,
    Observation,
    Opportunity,
    OpportunityEvidence,
    Organization,
    OutboxEvent,
    SourceConnection,
)
from aeo_worker import opportunity_analysis as worker
from aeo_worker.leases import JobLease
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DATABASE_URL = os.getenv("AEO_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    DATABASE_URL is None,
    reason="Set AEO_TEST_DATABASE_URL to run PostgreSQL integration tests",
)


@dataclass
class Harness:
    sessions: object
    tenant: object
    asset: object
    source: object
    slug: str
    clock: datetime

    async def analyze(self, *, lease=None):
        await worker.handle_github_opportunity_analysis(
            {"source_connection_id": str(self.source)}, lease
        )

    def observation(
        self,
        run_id,
        at,
        *,
        attempt=1,
        state="failure",
        name="Backend CI",
        branch="main",
        source_key=None,
        classification="internal",
    ):
        record = normalize_workflow_run(
            {
                "id": run_id,
                "run_attempt": attempt,
                "name": name,
                "head_branch": branch,
                "status": "completed" if state in {"success", "failure"} else state,
                "conclusion": state if state in {"success", "failure"} else None,
                "created_at": (at - timedelta(hours=1)).isoformat(),
                "updated_at": at.isoformat(),
                "html_url": f"https://github.com/{self.slug}/actions/runs/{run_id}",
            },
            classification=classification,
        )
        return Observation(
            id=uuid4(),
            tenant_id=self.tenant,
            asset_id=self.asset,
            source_key=source_key or f"github:{self.slug}",
            source_event_id=record.source_event_id,
            event_type=record.event_type,
            title=record.title,
            summary=record.summary,
            external_url=record.external_url,
            occurred_at=record.occurred_at,
            observed_at=self.clock,
            classification=classification,
            status="accepted",
        )

    async def add(self, *rows):
        async with self.sessions.begin() as session:
            session.add_all(rows)

    async def rows(self, model):
        async with self.sessions() as session:
            return tuple(await session.scalars(select(model).where(model.tenant_id == self.tenant)))

    async def decision(self):
        async with self.sessions() as session:
            audit = await session.scalar(
                select(AuditEvent)
                .where(
                    AuditEvent.tenant_id == self.tenant, AuditEvent.action == "discovery.decided"
                )
                .order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc())
                .limit(1)
            )
            return DiscoveryDecision.model_validate(audit.details)

    async def counts(self):
        async with self.sessions() as session:
            return tuple(
                [
                    await session.scalar(
                        select(func.count())
                        .select_from(model)
                        .where(model.tenant_id == self.tenant)
                    )
                    for model in (Finding, Opportunity, OpportunityEvidence, OutboxEvent)
                ]
            )


@pytest.fixture
async def harness(monkeypatch):
    engine = create_async_engine(DATABASE_URL, hide_parameters=True)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    tenant, asset, source = uuid4(), uuid4(), uuid4()
    slug = f"aeo-test/opportunity-{asset.hex}"
    now = datetime.now(UTC).replace(microsecond=0)
    h = Harness(sessions, tenant, asset, source, slug, now)

    monkeypatch.setattr(worker, "get_session_factory", lambda: sessions)
    try:
        async with sessions.begin() as session:
            session.add(
                Organization(id=tenant, slug=f"discovery-{tenant.hex}", name="Discovery fixture")
            )
            await session.flush()
            session.add(
                Asset(
                    id=asset,
                    tenant_id=tenant,
                    asset_type="repository",
                    name="Fixture",
                    canonical_ref=f"https://github.com/{slug}",
                    status="active",
                )
            )
            await session.flush()
            session.add(
                SourceConnection(
                    id=source,
                    tenant_id=tenant,
                    asset_id=asset,
                    provider="github",
                    external_id=slug,
                    canonical_url=f"https://github.com/{slug}",
                    next_sync_at=now,
                )
            )
        yield h
    finally:
        async with sessions.begin() as session:
            for model in (
                OpportunityEvidence,
                Opportunity,
                Finding,
                Observation,
                AuditEvent,
                OutboxEvent,
                Job,
                SourceConnection,
                Asset,
                Organization,
            ):
                if model is Organization:
                    await session.execute(delete(model).where(model.id == tenant))
                else:
                    await session.execute(delete(model).where(model.tenant_id == tenant))
        await engine.dispose()


def _freeze_clock(harness, monkeypatch):
    # Test-only clock seam for elapsed windows; never alter persisted evidence.
    async def test_clock(_session):
        return harness.clock

    monkeypatch.setattr(worker, "database_clock", test_clock)


async def test_analysis_expires_and_reopens_candidates_without_losing_triage_or_evidence(
    harness, monkeypatch
):
    h = harness
    _freeze_clock(h, monkeypatch)
    start = h.clock
    original = [h.observation(i, start - timedelta(days=7) + timedelta(hours=i)) for i in (1, 2, 3)]
    await h.add(*original)
    await h.analyze()
    (opportunity,) = await h.rows(Opportunity)
    (finding,) = await h.rows(Finding)
    assert opportunity.status == finding.status == "proposed"
    assert opportunity.row_version == 1
    assert len(opportunity.assessment["evidence_refs"]) == 3
    assert finding.assessment["confidence_band"] == "low"
    assert len(finding.assessment["alternatives"]) >= 2
    assert opportunity.assessment["goal_ids"] == []
    assert await h.counts() == (1, 1, 3, 1)
    assert (await h.decision()).selected_action == "GATHER_EVIDENCE"

    await h.analyze()
    assert await h.counts() == (1, 1, 3, 1)
    assert (await h.decision()).selected_action == "DO_NOTHING"
    h.clock = start + timedelta(hours=1, minutes=30)
    await h.analyze()
    (opportunity,) = await h.rows(Opportunity)
    assert opportunity.status == "proposed" and opportunity.row_version == 2
    assert len(opportunity.assessment["evidence_refs"]) == 2

    h.clock = start + timedelta(hours=2, minutes=30)
    await h.analyze()
    (opportunity,) = await h.rows(Opportunity)
    (finding,) = await h.rows(Finding)
    assert opportunity.status == finding.status == "expired"
    assert opportunity.row_version == 3 and await h.counts() == (1, 1, 3, 3)
    # Newly received but old event-time observations cannot reopen.
    await h.add(*(h.observation(i, h.clock - timedelta(minutes=10)) for i in (4, 5, 6)))
    await h.analyze()
    assert (await h.rows(Opportunity))[0].status == "expired"
    h.clock += timedelta(hours=25)
    await h.analyze()
    assert (await h.rows(Opportunity))[0].status == "expired"
    await h.add(h.observation(7, h.clock - timedelta(minutes=1)))
    await h.analyze()
    (opportunity,) = await h.rows(Opportunity)
    assert opportunity.status == "proposed" and opportunity.row_version == 4
    assert await h.counts() == (1, 1, 7, 4)
    versions = sorted(event.aggregate_version for event in await h.rows(OutboxEvent))
    assert versions == [1, 2, 3, 4]
    assert (await h.rows(Finding))[0].first_seen_at == original[0].occurred_at

    async with h.sessions.begin() as session:
        await session.execute(
            update(Opportunity).where(Opportunity.id == opportunity.id).values(status="accepted")
        )
    await h.add(h.observation(8, h.clock - timedelta(seconds=10)))
    await h.analyze()
    assert (await h.rows(Opportunity))[0].status == "accepted"
    assert await h.counts() == (1, 1, 7, 4)
    decision = await h.decision()
    assert decision.cluster_decisions[0].disposition == "human_triage_retained"
    assert decision.selected_action == "DO_NOTHING"


async def test_twenty_persisted_ci_alerts_form_one_read_only_high_severity_opportunity(harness):
    h = harness
    observations = [h.observation(i, h.clock - timedelta(minutes=i)) for i in range(1, 21)]
    # A real persisted unrelated-source observation on this asset is not in
    # this source's evidence population.
    unrelated = h.observation(
        999, h.clock - timedelta(minutes=1), source_key="github:unrelated/repo"
    )
    await h.add(*observations, unrelated)
    # Concurrent recompute cannot generate duplicate findings/opportunities.
    async with asyncio.TaskGroup() as group:
        group.create_task(h.analyze())
        group.create_task(h.analyze())
    (finding,) = await h.rows(Finding)
    (opportunity,) = await h.rows(Opportunity)
    assert finding.severity == "high" and float(finding.confidence) == worker.LOW_CAUSAL_CONFIDENCE
    assert finding.assessment["confidence_band"] == "low"
    assessment = OpportunityAssessment.model_validate(opportunity.assessment)
    assert opportunity.risk_class == assessment.risk_class == "R0"
    assert assessment.decision.signal_severity == "high"
    assert assessment.decision.disposition == "INVESTIGATE"
    assert assessment.decision.write_authorized is False
    assert assessment.candidate_action == "GATHER_EVIDENCE"
    assert set(assessment.evidence_refs) == {row.id for row in observations}
    assert opportunity.row_version == 1
    assert await h.counts() == (1, 1, 20, 1)
    assert not await h.rows(Job)
    audit = [
        DiscoveryDecision.model_validate(row.details)
        for row in await h.rows(AuditEvent)
        if row.action == "discovery.decided"
    ]
    assert len(audit) == 2
    assert {d.selected_action for d in audit} == {"GATHER_EVIDENCE", "DO_NOTHING"}
    assert len({d.input_observation_digest for d in audit}) == 1
    for decision in audit:
        assert decision.dedup_report.scanned_observations == 20
        assert decision.dedup_report.current_failed_runs == 20
        assert decision.dedup_report.candidate_clusters == 1
        assert decision.cluster_decisions[0].decision.write_authorized is False
    (event,) = await h.rows(OutboxEvent)
    assert event.event_type == "opportunity.proposed"
    assert event.payload["assessment"]["decision"]["write_authorized"] is False
    # A new snapshot of the same failing run is not a new investigation.
    await h.add(h.observation(1, h.clock - timedelta(seconds=5), attempt=2))
    await h.analyze()
    assert await h.counts() == (1, 1, 20, 1)
    replay = await h.decision()
    assert replay.dedup_report.scanned_observations == 21
    assert replay.dedup_report.current_failed_runs == 20
    assert replay.cluster_decisions[0].disposition == "unchanged"
    assert replay.selected_action == "DO_NOTHING"


async def test_new_attempts_of_historical_runs_cannot_reopen_expired_opportunity(
    harness, monkeypatch
):
    h = harness
    _freeze_clock(h, monkeypatch)
    await h.add(*(h.observation(i, h.clock - timedelta(minutes=i)) for i in (1, 2, 3)))
    await h.analyze()
    h.clock += timedelta(days=8)
    await h.analyze()
    assert (await h.rows(Opportunity))[0].status == "expired"
    h.clock += timedelta(hours=25)
    await h.add(*(h.observation(i, h.clock - timedelta(minutes=i), attempt=2) for i in (1, 2, 3)))
    await h.analyze()
    assert (await h.rows(Opportunity))[0].status == "expired"
    assert await h.counts() == (1, 1, 3, 2)
    assert (await h.decision()).cluster_decisions[0].disposition == "cooldown_or_no_new_evidence"
    await h.add(h.observation(4, h.clock - timedelta(seconds=1)))
    await h.analyze()
    assert (await h.rows(Opportunity))[0].status == "proposed"
    assert await h.counts() == (1, 1, 7, 3)


async def test_replay_storm_latest_attempt_and_success_are_reconciled_before_clustering(harness):
    h = harness
    await h.add(*(h.observation(1, h.clock - timedelta(minutes=i + 2)) for i in range(20)))
    await h.analyze()
    assert await h.counts() == (0, 0, 0, 0)
    decision = await h.decision()
    assert decision.dedup_report.scanned_observations == 20
    assert decision.dedup_report.distinct_runs == 1
    assert decision.dedup_report.superseded_or_replayed_observations == 19
    await h.add(*(h.observation(i, h.clock - timedelta(minutes=2)) for i in (2, 3)))
    await h.analyze()
    assert await h.counts() == (1, 1, 3, 1)
    # Attempt 2 success suppresses even a later arriving higher event time on
    # old attempt 1; a success update suppresses another run's failure.
    await h.add(
        h.observation(1, h.clock - timedelta(minutes=1), attempt=2, state="success"),
        h.observation(1, h.clock - timedelta(seconds=30)),
        h.observation(2, h.clock - timedelta(seconds=20), state="success"),
    )
    await h.analyze()
    assert (await h.rows(Opportunity))[0].status == "expired"
    assert await h.counts() == (1, 1, 3, 2)
    decision = await h.decision()
    assert decision.dedup_report.current_failed_runs == 1
    assert decision.dedup_report.distinct_runs == 3


async def test_incomplete_bounded_or_paused_scan_does_not_expire_or_create_candidates(
    harness, monkeypatch
):
    h = harness
    await h.add(*(h.observation(i, h.clock - timedelta(minutes=i)) for i in (1, 2, 3)))
    await h.analyze()
    assert await h.counts() == (1, 1, 3, 1)
    with monkeypatch.context() as patch:
        patch.setattr(worker, "MAX_DISCOVERY_OBSERVATIONS", 2)
        await h.analyze()
        assert (await h.decision()).scan_status == "bounded"
    # Equivalent UTC time encoded differently yields two distinct storage
    # identities but the same logical version. Keep the contradiction, not a
    # guessed current failure count, and freeze candidate reconciliation.
    conflict = h.observation(1, h.clock - timedelta(minutes=1), state="success")
    conflict.source_event_id = conflict.source_event_id.replace("+00:00", "Z")
    await h.add(conflict)
    await h.analyze()
    decision = await h.decision()
    assert decision.scan_status == "incomplete" and decision.dedup_report.conflicting_runs == 1
    assert await h.counts() == (1, 1, 3, 1)
    await h.add(h.observation(1, h.clock - timedelta(seconds=10)))
    # A malformed accepted projection is unknown, not a proof that a failure
    # was resolved. No partial finding update or expiry is allowed.
    invalid = h.observation(4, h.clock - timedelta(minutes=4))
    invalid.summary = "malformed projection"
    await h.add(invalid)
    await h.analyze()
    decision = await h.decision()
    assert decision.scan_status == "incomplete" and decision.dedup_report.invalid_observations == 1
    assert decision.selected_action == "DO_NOTHING"
    assert (await h.rows(Opportunity))[0].status == "proposed"
    assert await h.counts() == (1, 1, 3, 1)
    async with h.sessions.begin() as session:
        await session.execute(
            update(SourceConnection).where(SourceConnection.id == h.source).values(status="paused")
        )
    await h.analyze()
    assert (await h.decision()).scan_status == "unavailable"
    assert await h.counts() == (1, 1, 3, 1)


async def test_discovery_job_lease_is_bound_to_source_tenant_and_payload(harness):
    h = harness
    await h.add(*(h.observation(i, h.clock - timedelta(minutes=i)) for i in (1, 2, 3)))
    job = Job(
        id=uuid4(),
        tenant_id=h.tenant,
        job_type="opportunity.analyze_github",
        payload={"source_connection_id": str(uuid4())},
        status="running",
        locked_by="fixture-owner",
        locked_at=h.clock,
        available_at=h.clock,
    )
    await h.add(job)
    with pytest.raises(ValueError, match="source binding mismatch"):
        await h.analyze(lease=JobLease(job_id=job.id, owner="fixture-owner"))
    assert await h.counts() == (0, 0, 0, 0)
    async with h.sessions.begin() as session:
        await session.execute(
            update(Job)
            .where(Job.id == job.id)
            .values(payload={"source_connection_id": str(h.source)})
        )
    await h.analyze(lease=JobLease(job_id=job.id, owner="fixture-owner"))
    assert await h.counts() == (1, 1, 3, 1)
