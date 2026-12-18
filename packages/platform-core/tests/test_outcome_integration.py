"""Real PostgreSQL tests for the independent outcome registry.

The CI projection is built from fixture payload bytes by the production
projection function. Artifact metadata and lifecycle records are real DB
records. Existing mission lifecycle fixtures simulate an internal delivery
ledger milestone, never an external PR/deployment receipt. Time advancement
is test-only, to exercise elapsed windows without sleeping for seven days.
"""

import asyncio
import hashlib
import json
import os
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import test_missions_integration
from aeo_api.auth import AccessContext, get_access_context
from aeo_api.main import create_app
from aeo_contracts.ci_metrics import CI_SUCCESS_SOURCE
from aeo_contracts.goals import GoalSpec
from aeo_contracts.governance import Principal, PrincipalType, contract_digest
from aeo_contracts.missions import MissionState
from aeo_contracts.outcomes import InconclusiveReason, ObservationStatus
from aeo_platform import missions as mission_service
from aeo_platform import outcome_observer
from aeo_platform.ci_metrics import build_ci_snapshot
from aeo_platform.db import get_session
from aeo_platform.goal_models import GoalVersion
from aeo_platform.models import (
    ArtifactMetadata,
    AuditEvent,
    Goal,
    Observation,
    SourceConnection,
    SourceCursor,
)
from aeo_platform.outcome_models import OutcomeBaselineRow, OutcomeReportRow
from aeo_platform.outcome_observer import OutcomeError, OutcomeErrorCode, OutcomeObserver
from httpx import ASGITransport, AsyncClient
from mission_test_fixtures import sample_checkpoint
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError

ledger = test_missions_integration.ledger

pytestmark = pytest.mark.skipif(
    not os.getenv("AEO_TEST_DATABASE_URL"), reason="Requires disposable migrated PostgreSQL"
)
S = MissionState
P = ObservationStatus
R = InconclusiveReason


@dataclass
class Harness:
    ledger: object
    source: UUID
    key: str
    observer: OutcomeObserver

    async def run(self, operation, **kwargs):
        return await self.ledger.run(operation, **kwargs)

    async def pin(self):
        return await self.run(self.observer.pin_baseline, mission_id=self.ledger.spec.id)

    async def observe(self):
        return await self.run(self.observer.observe, mission_id=self.ledger.spec.id)

    async def count(self, model):
        async with self.ledger.sessions() as session:
            return await session.scalar(
                select(func.count()).select_from(model).where(model.tenant_id == self.ledger.tenant)
            )

    async def poll(self, collected_at, runs, *, covered=True):
        """Persist the same typed CI projection as trusted ingestion."""
        rows = []
        tenant, asset = self.ledger.tenant, self.ledger.asset
        async with self.ledger.sessions.begin() as session:
            for run_id, attempt, conclusion, created, updated in runs:
                body = json.dumps(
                    {
                        "id": run_id,
                        "run_attempt": attempt,
                        "kind": "workflow_run",
                        "created_at": created.isoformat(),
                        "updated_at": updated.isoformat(),
                        "status": "completed",
                        "conclusion": conclusion,
                    },
                    sort_keys=True,
                ).encode()
                sha = hashlib.sha256(body).hexdigest()
                key = f"fixture/outcome/{uuid4()}"
                obs_id = uuid4()
                row = {
                    "id": obs_id,
                    "tenant_id": tenant,
                    "asset_id": asset,
                    "source_key": self.key,
                    "source_event_id": f"workflow_run:{run_id}:{attempt}:{updated.isoformat()}",
                    "event_type": "github.workflow_run.observed",
                    "classification": "internal",
                    "status": "accepted",
                    "occurred_at": updated,
                    "observed_at": collected_at,
                    "payload_ref": "artifact://" + key,
                    "payload_digest": "sha256:" + sha,
                }
                metadata = {
                    "id": uuid4(),
                    "tenant_id": tenant,
                    "storage_key": key,
                    "media_type": "application/json",
                    "size_bytes": len(body),
                    "sha256": sha,
                    "classification": "internal",
                }
                rows.append((metadata, row, key, body))
                session.add(ArtifactMetadata(**metadata))
                session.add(Observation(**row))
            snapshot = build_ci_snapshot(
                rows,
                collected_at=collected_at,
                workflow_since=collected_at - timedelta(days=31) if covered else None,
            )
            assert snapshot is not None
            source = await session.get(SourceConnection, self.source)
            source.last_sync_completed_at = collected_at
            source.last_error_code = None
            source.sync_status = "idle"
            cursor = await session.scalar(
                select(SourceCursor).where(
                    SourceCursor.tenant_id == tenant, SourceCursor.source_key == self.key
                )
            )
            projection = {"ci_metrics": snapshot.model_dump(mode="json")}
            if cursor is None:
                session.add(
                    SourceCursor(
                        id=uuid4(), tenant_id=tenant, source_key=self.key, cursor=projection
                    )
                )
            else:
                cursor.cursor = projection
            return snapshot

    async def approve(self):
        view = (await self.ledger.create()).mission
        for state in (S.ELIGIBILITY_CHECK, S.APPROVED):
            view = (await self.ledger.transition(view, state)).mission
        return view

    async def deliver_fixture(self, view):
        # This fixture uses the existing synthetic lifecycle gates ONLY to
        # exercise persisted milestone handling. The observer cannot turn them
        # into independent deployment evidence or a verified outcome.
        for state in (S.RESERVING, S.PLANNING, S.EXECUTING):
            view = (await self.ledger.transition(view, state)).mission
        view = (await self.ledger.checkpoint(view, sample_checkpoint(view))).mission
        for state in (
            S.VERIFYING,
            S.READY_TO_DELIVER,
            S.WAITING_APPROVAL,
            S.DELIVERING,
            S.PENDING_OUTCOME,
        ):
            view = (await self.ledger.transition(view, state)).mission
        return view


@pytest.fixture
async def outcome_fixture(ledger):
    actor = Principal(id=uuid4(), tenant_id=ledger.tenant, type=PrincipalType.SERVICE_WORKER)
    observer = OutcomeObserver(authenticated_principal=actor, configured_principal=actor)
    source = uuid4()
    external = "fixture/" + ledger.asset.hex
    harness = Harness(ledger, source, "github:" + external, observer)
    try:
        async with ledger.sessions.begin() as session:
            old = await session.get(GoalVersion, (ledger.goal, 1))
            spec = GoalSpec.model_validate(old.spec)
            charter = GoalSpec.model_validate(
                {
                    **spec.model_dump(mode="json"),
                    "measures": [
                        {
                            "id": "ci_rate",
                            "sli": "Completed CI success ratio",
                            "target": 0.9,
                            "window": "7d",
                            "source": CI_SUCCESS_SOURCE,
                            "min_sample_size": 2,
                        }
                    ],
                }
            )
            session.add(
                GoalVersion(
                    tenant_id=ledger.tenant,
                    goal_id=ledger.goal,
                    version=2,
                    spec=charter.model_dump(mode="json"),
                    created_by=ledger.owner,
                )
            )
            await session.execute(
                update(Goal).where(Goal.id == ledger.goal).values(current_version=2)
            )
            await session.execute(
                text(
                    "INSERT INTO identity.asset_acl (id,tenant_id,asset_id,principal_type,principal_id,permission) "
                    "VALUES (:id,:tenant,:asset,'human_user',:owner,'repo_read')"
                ),
                {
                    "id": uuid4(),
                    "tenant": ledger.tenant,
                    "asset": ledger.asset,
                    "owner": ledger.owner,
                },
            )
            session.add(
                SourceConnection(
                    id=source,
                    tenant_id=ledger.tenant,
                    asset_id=ledger.asset,
                    provider="github",
                    external_id=external,
                    canonical_url="https://github.com/" + external,
                    next_sync_at=datetime.now(UTC),
                )
            )
        ledger.spec = ledger.spec.model_copy(update={"goal_version": 2})
        yield harness
    finally:
        async with ledger.sessions.begin() as session:
            for model in (
                OutcomeReportRow,
                OutcomeBaselineRow,
                Observation,
                ArtifactMetadata,
                SourceCursor,
                SourceConnection,
            ):
                await session.execute(
                    model.__table__.delete().where(model.tenant_id == ledger.tenant)
                )
            await session.execute(
                text("DELETE FROM identity.asset_acl WHERE tenant_id=:tenant"),
                {"tenant": ledger.tenant},
            )


def runs(at, ids=(1, 2), conclusions=("failure", "success"), *, attempt=1):
    return [
        (i, attempt, result, at - timedelta(hours=3), at - timedelta(hours=2))
        for i, result in zip(ids, conclusions, strict=True)
    ]


def clock(monkeypatch, now):
    async def fixture_clock(session):
        return now

    monkeypatch.setattr(outcome_observer, "database_clock", fixture_clock)


async def test_pinned_baseline_and_full_post_window_are_inconclusive(outcome_fixture, monkeypatch):
    h = outcome_fixture
    before = datetime.now(UTC) - timedelta(minutes=5)
    await h.poll(before, runs(before))
    view = await h.approve()
    # Concurrent pin attempts persist exactly one original baseline.
    a, b = await asyncio.wait_for(asyncio.gather(h.pin(), h.pin()), timeout=15)
    assert a == b
    assert await h.count(OutcomeBaselineRow) == 1
    assert a.goal_version == 2 and a.plan_version == view.current_plan_version
    assert a.sources[0].successful == 1 and a.sources[0].total == 2
    assert (await h.observe()).status is P.WAITING_DELIVERY
    # Ingesting a new projection after pin cannot overwrite the selected baseline.
    newer = datetime.now(UTC) - timedelta(minutes=1)
    await h.poll(newer, runs(newer, (3, 4), ("success", "success")))
    assert await h.pin() == a
    pending = await h.deliver_fixture(view)
    first = await h.observe()
    assert first.status is P.WAITING_WINDOW
    assert first.due_at == pending.updated_at + timedelta(days=7)
    assert first.review_by == first.due_at + timedelta(hours=24)
    assert await h.count(OutcomeReportRow) == 0

    # A complete poll whose window still includes the ledger milestone is too early.
    early = first.due_at - timedelta(seconds=1)
    await h.poll(early, runs(early, (10, 11), ("success", "success")))
    clock(monkeypatch, first.due_at + timedelta(minutes=5))
    assert (await h.observe()).status is P.WAITING_EVIDENCE
    assert await h.count(OutcomeReportRow) == 0

    # Fresh post evidence whose population is entirely after the milestone.
    post = first.due_at + timedelta(minutes=2)
    await h.poll(post, runs(post, (20, 21), ("success", "success")))
    result, replay = await asyncio.wait_for(asyncio.gather(h.observe(), h.observe()), timeout=15)
    assert result == replay and result.status is P.RECORDED
    report = result.report
    assert report.status == "OUTCOME_INCONCLUSIVE"
    assert set(report.reasons) == {R.NO_CAUSAL_CONTROLS, R.DEPLOYMENT_RECEIPT_UNVERIFIED}
    assert report.baseline_digest == contract_digest(a)
    assert report.baseline_provenance_verified
    assert report.milestone.kind == "mission_delivery_ledger_only"
    assert report.milestone.recorded_at == pending.updated_at
    assert report.post_sources[0].successful == 2 and report.post_sources[0].total == 2
    assert not {"uplift", "effect_size", "outcome_verified"}.intersection(report.model_dump())
    assert (await h.ledger.current()).state is S.PENDING_OUTCOME
    assert await h.count(OutcomeReportRow) == 1
    async with h.ledger.sessions() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(AuditEvent)
            .where(
                AuditEvent.tenant_id == h.ledger.tenant,
                AuditEvent.action == "outcome.observation.recorded",
            )
        )
        assert count == 1
    for model, field in ((OutcomeBaselineRow, "baseline"), (OutcomeReportRow, "report")):
        with pytest.raises(DBAPIError):
            async with h.ledger.sessions.begin() as session:
                await session.execute(
                    update(model).where(model.tenant_id == h.ledger.tenant).values({field: {}})
                )

    # Live owner ACL is required even when an immutable report already exists.
    async with h.ledger.sessions.begin() as session:
        await session.execute(
            text("DELETE FROM identity.asset_acl WHERE tenant_id=:tenant"),
            {"tenant": h.ledger.tenant},
        )
    with pytest.raises(OutcomeError) as denied:
        await h.observe()
    assert denied.value.code is OutcomeErrorCode.DENIED


@pytest.mark.parametrize(
    "mode",
    ["unknown_coverage", "source_outage", "overlapping_run", "metadata_removed", "zero_samples"],
)
async def test_invalid_or_insufficient_post_evidence_never_claims_success(
    outcome_fixture, monkeypatch, mode
):
    h = outcome_fixture
    before = datetime.now(UTC) - timedelta(minutes=5)
    await h.poll(before, runs(before))
    view = await h.approve()
    baseline = await h.pin()
    pending = await h.deliver_fixture(view)
    due = pending.updated_at + timedelta(days=7)
    post = due + timedelta(minutes=2)
    now = due + timedelta(minutes=5)
    if mode == "unknown_coverage":
        await h.poll(post, runs(post, (20, 21)), covered=False)
    elif mode == "source_outage":
        async with h.ledger.sessions.begin() as session:
            await session.execute(
                update(SourceConnection)
                .where(SourceConnection.id == h.source)
                .values(sync_status="failed")
            )
    elif mode == "overlapping_run":
        await h.poll(post, runs(post, (1, 2), attempt=2))
    elif mode == "metadata_removed":
        await h.poll(post, runs(post, (20, 21)))
        async with h.ledger.sessions.begin() as session:
            await session.execute(
                ArtifactMetadata.__table__.delete().where(
                    ArtifactMetadata.tenant_id == h.ledger.tenant,
                    ArtifactMetadata.sha256
                    == baseline.sources[0]
                    .population.evidence[0]
                    .payload_digest.removeprefix("sha256:"),
                )
            )
    else:
        await h.poll(post, [])

    clock(monkeypatch, now)
    first = await h.observe()
    if mode in {"unknown_coverage", "source_outage", "overlapping_run"}:
        assert first.status is P.WAITING_EVIDENCE
        # At the review cutoff the absent/invalid population is explicit.
        clock(monkeypatch, due + timedelta(hours=24))
        first = await h.observe()
    report = first.report
    assert first.status is P.RECORDED and report.status == "OUTCOME_INCONCLUSIVE"
    assert R.NO_CAUSAL_CONTROLS in report.reasons
    assert R.DEPLOYMENT_RECEIPT_UNVERIFIED in report.reasons
    if mode in {"unknown_coverage", "source_outage"}:
        assert R.POST_EVIDENCE_UNAVAILABLE in report.reasons and report.post_sources is None
    elif mode == "overlapping_run":
        # The old poll is stale exactly at the cutoff in some cases; here it
        # was collected two minutes after the window, so overlap remains visible.
        assert R.POPULATION_CHANGED in report.reasons and report.post_sources is None
    elif mode == "metadata_removed":
        assert R.BASELINE_PROVENANCE_UNAVAILABLE in report.reasons
        assert not report.baseline_provenance_verified and report.post_sources is None
    else:
        assert R.INSUFFICIENT_SAMPLES in report.reasons and report.post_sources[0].total == 0
    assert (await h.ledger.current()).state is S.PENDING_OUTCOME


async def test_no_retroactive_pin_and_observer_identity_is_bound(outcome_fixture):
    h = outcome_fixture
    view = await h.approve()
    # No source data cannot become an empty success population.
    with pytest.raises(OutcomeError) as missing:
        await h.pin()
    assert missing.value.code is OutcomeErrorCode.EVIDENCE_UNAVAILABLE
    runtime = view.warrant.principal
    worker_runtime = Principal(
        id=runtime.id, tenant_id=runtime.tenant_id, type=PrincipalType.SERVICE_WORKER
    )
    impostor = OutcomeObserver(
        authenticated_principal=worker_runtime, configured_principal=worker_runtime
    )
    with pytest.raises(OutcomeError) as executor:
        await h.run(impostor.pin_baseline, mission_id=view.spec.id)
    assert executor.value.code is OutcomeErrorCode.DENIED
    with pytest.raises(OutcomeError):
        OutcomeObserver(authenticated_principal=runtime, configured_principal=runtime)
    worker = Principal(id=uuid4(), tenant_id=h.ledger.tenant, type=PrincipalType.SERVICE_WORKER)
    other = Principal(id=uuid4(), tenant_id=h.ledger.tenant, type=PrincipalType.SERVICE_WORKER)
    with pytest.raises(OutcomeError):
        OutcomeObserver(authenticated_principal=worker, configured_principal=other)
    tenant_worker = Principal(id=uuid4(), tenant_id=uuid4(), type=PrincipalType.SERVICE_WORKER)
    foreign = OutcomeObserver(
        authenticated_principal=tenant_worker, configured_principal=tenant_worker
    )
    with pytest.raises(OutcomeError) as missing_tenant:
        await h.run(foreign.pin_baseline, mission_id=view.spec.id)
    assert missing_tenant.value.code is OutcomeErrorCode.NOT_FOUND

    before = datetime.now(UTC) - timedelta(minutes=5)
    await h.poll(before, runs(before))
    await h.deliver_fixture(view)
    with pytest.raises(OutcomeError) as late:
        await h.pin()
    assert late.value.code is OutcomeErrorCode.INVALID_STATE
    with pytest.raises(OutcomeError) as no_baseline:
        await h.observe()
    assert no_baseline.value.code is OutcomeErrorCode.BASELINE_MISSING
    assert await h.count(OutcomeReportRow) == 0


async def test_pending_sweep_pages_and_raw_outcome_status_constraint(outcome_fixture, monkeypatch):
    h = outcome_fixture
    before = datetime.now(UTC) - timedelta(minutes=5)
    await h.poll(before, runs(before))
    approved = await h.approve()
    await h.pin()
    factory = h.ledger.sessions
    assert (await h.observer.sweep(factory)).checked == 0

    # A second pending mission without a pin must produce an explicit error,
    # not disappear from the independent observer's scan.
    second_ledger = replace(h.ledger, spec=h.ledger.spec.model_copy(update={"id": uuid4()}))
    second = replace(h, ledger=second_ledger)
    second_pending = await second.deliver_fixture(await second.approve())
    pending = await h.deliver_fixture(approved)
    delivery_event = (await h.ledger.events())[-1]
    for invalid in ({}, {"status": None}, {"status": "OUTCOME_VERIFIED"}):
        with pytest.raises(DBAPIError, match="ck_outcome_report_document"):
            async with factory.begin() as session:
                await session.execute(
                    OutcomeReportRow.__table__.insert().values(
                        tenant_id=h.ledger.tenant,
                        mission_id=h.ledger.spec.id,
                        plan_version=pending.current_plan_version,
                        delivery_event_id=delivery_event.id,
                        recorded_at=pending.updated_at,
                        report=invalid,
                        digest="sha256:" + "a" * 64,
                    )
                )
    # Page by mission identity; waiting windows cannot hide later work.
    page1 = await h.observer.sweep(factory, limit=1)
    assert page1.checked == 1 and page1.next_cursor is not None
    page2 = await h.observer.sweep(factory, after=page1.next_cursor, limit=1)
    assert page2.checked == 1 and page2.next_cursor is None
    assert page1.waiting_window + page2.waiting_window == 1
    assert page1.failures + page2.failures == (
        (second_pending.spec.id, OutcomeErrorCode.BASELINE_MISSING),
    )

    foreign = Principal(id=uuid4(), tenant_id=uuid4(), type=PrincipalType.SERVICE_WORKER)
    foreign_observer = OutcomeObserver(
        authenticated_principal=foreign, configured_principal=foreign
    )
    assert (await foreign_observer.sweep(factory)).checked == 0

    due = pending.updated_at + timedelta(days=7)
    post = due + timedelta(minutes=2)
    await h.poll(post, runs(post, (20, 21), ("success", "success")))
    clock(monkeypatch, due + timedelta(minutes=5))
    sweep = await h.observer.sweep(factory)
    assert sweep.checked == 2 and sweep.reports == 1
    assert sweep.failures == ((second_pending.spec.id, OutcomeErrorCode.BASELINE_MISSING),)
    assert (await h.observe()).report.status == "OUTCOME_INCONCLUSIVE"
    again = await h.observer.sweep(factory)
    assert again.checked == 1 and again.reports == 0
    assert again.failures == sweep.failures


async def test_real_outcome_gate_and_read_only_http(outcome_fixture, monkeypatch):
    h = outcome_fixture
    actor = Principal(id=h.ledger.owner, tenant_id=h.ledger.tenant, type=PrincipalType.HUMAN_USER)
    before = datetime.now(UTC) - timedelta(minutes=5)
    await h.poll(before, runs(before))
    approved = await h.approve()
    identity = [AccessContext(actor.tenant_id, actor.id)]
    app = create_app()

    async def session_dependency():
        async with h.ledger.sessions() as session:
            yield session

    app.dependency_overrides[get_session] = session_dependency
    app.dependency_overrides[get_access_context] = lambda: identity[0]
    path = f"/v1/missions/{approved.spec.id}/outcome"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture") as client:
        empty = await client.get(path)
        assert empty.status_code == 200 and empty.json()["status"] == "BASELINE_NOT_PINNED"
        assert empty.headers["Cache-Control"] == "no-store"
        baseline = await h.pin()
        assert (await client.get(path)).json()["status"] == "WAITING_DELIVERY"
        pending = await h.deliver_fixture(approved)
        assert not await h.run(h.observer.finalize_inconclusive, mission_id=pending.spec.id)
        assert (await client.get(path)).json()["status"] == "WAITING_WINDOW"
        due = pending.updated_at + timedelta(days=7)
        post = due + timedelta(minutes=2)
        await h.poll(post, runs(post, (20, 21), ("success", "success")))
        now = due + timedelta(minutes=5)
        clock(monkeypatch, now)

        # Time advancement only; the actual resolver, transition, CAS, and
        # audit/outbox are production code, not fixture transition gates.
        async def fixture_clock(session):
            return now

        monkeypatch.setattr(mission_service, "_clock", fixture_clock)
        report = (await h.observe()).report
        body = (await client.get(path)).json()
        assert body["mission_state"] == "PENDING_OUTCOME"
        assert body["baseline"]["digest"] == contract_digest(baseline)
        assert body["report"]["digest"] == contract_digest(report)
        assert body["report"]["post_sources"][0]["successful"] == 2
        assert "payload_ref" not in json.dumps(body) and "uplift" not in body
        assert "observation_id" not in json.dumps(body)
        assert (await client.post(path, json={"status": "OUTCOME_VERIFIED"})).status_code == 405

        # A different configured observer cannot finalize this receipt.
        other = Principal(id=uuid4(), tenant_id=actor.tenant_id, type=PrincipalType.SERVICE_WORKER)
        with pytest.raises(OutcomeError) as denied:
            await h.run(
                OutcomeObserver(
                    authenticated_principal=other, configured_principal=other
                ).finalize_inconclusive,
                mission_id=pending.spec.id,
            )
        assert denied.value.code is OutcomeErrorCode.DENIED
        sweep = await h.observer.sweep(h.ledger.sessions, finalize=True)
        assert sweep.reports == 1 and not sweep.failures
        current = await h.ledger.current()
        assert current.state is S.OUTCOME_INCONCLUSIVE
        events = await h.ledger.events()
        assert events[-1].evidence_digest == contract_digest(report)
        assert events[-1].artifact_digest == pending.delivered_artifact_digest
        assert not await h.run(h.observer.finalize_inconclusive, mission_id=pending.spec.id)
        assert (await h.observer.sweep(h.ledger.sessions, finalize=True)).checked == 0
        assert (await client.get(path)).json()["mission_state"] == "OUTCOME_INCONCLUSIVE"
        assert await h.count(OutcomeReportRow) == 1

        identity[0] = AccessContext(uuid4(), actor.id)
        assert (await client.get(path)).status_code == 404
        identity[0] = AccessContext(actor.tenant_id, uuid4())
        assert (await client.get(path)).status_code == 404
        identity[0] = AccessContext(actor.tenant_id, actor.id)
        async with h.ledger.sessions.begin() as session:
            await session.execute(
                text("DELETE FROM identity.asset_acl WHERE tenant_id=:tenant"),
                {"tenant": actor.tenant_id},
            )
        assert (await client.get(path)).status_code == 404
