"""Independent CI observer; only the inconclusive outcome gate is supported.

An installation binds an authenticated service-worker principal to its configured
observer principal. The interface accepts mission IDs only, never tenant IDs,
timestamps, evidence, outcomes, or causal claims from an API/model.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from uuid import UUID, uuid4, uuid5

from aeo_contracts.ci_metrics import CI_SUCCESS_SOURCE, MAX_POPULATION, WINDOWS, CISnapshot
from aeo_contracts.goals import GoalSpec
from aeo_contracts.governance import (
    Principal,
    PrincipalType,
    contract_digest,
    digest_tool_arguments,
)
from aeo_contracts.missions import (
    GateCheck,
    MissionOperation,
    MissionReason,
    MissionState,
    TransitionCommand,
    TrustedGateFacts,
)
from aeo_contracts.outcomes import (
    DeliveryMilestone,
    InconclusiveReason,
    MetricTarget,
    ObservationProgress,
    ObservationStatus,
    OutcomeBaseline,
    OutcomeReport,
    PopulationProof,
)
from pydantic import ValidationError
from sqlalchemy import and_, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aeo_platform.authority import active_member_role, database_clock, require_transaction
from aeo_platform.goal_models import GoalVersion
from aeo_platform.goals import GoalError, GoalPrincipal, _resolve_scope
from aeo_platform.mission_lifecycle import MissionError
from aeo_platform.mission_models import Mission, MissionEvent
from aeo_platform.missions import get_mission, transition_mission
from aeo_platform.models import (
    ArtifactMetadata,
    AuditEvent,
    Goal,
    Observation,
    Organization,
    OutboxEvent,
    SourceConnection,
    SourceCursor,
)
from aeo_platform.outcome_models import OutcomeBaselineRow, OutcomeReportRow

S = MissionState
R = InconclusiveReason
P = ObservationStatus
_PRE_EXECUTION = {S.APPROVED, S.RESERVING, S.PLANNING}


class OutcomeErrorCode(StrEnum):
    DENIED = "outcome_denied"
    NOT_FOUND = "outcome_not_found"
    INVALID_STATE = "outcome_invalid_state"
    UNSUPPORTED_METRIC = "outcome_unsupported_metric"
    EVIDENCE_UNAVAILABLE = "outcome_evidence_unavailable"
    BASELINE_MISSING = "outcome_baseline_missing"
    INCONSISTENT = "outcome_inconsistent"


@dataclass(frozen=True, slots=True)
class OutcomeSweep:
    """A bounded page of observation attempts; reports include replays."""

    next_cursor: UUID | None
    checked: int
    reports: int
    waiting_window: int
    waiting_evidence: int
    failures: tuple[tuple[UUID, OutcomeErrorCode], ...]


class OutcomeError(ValueError):
    def __init__(self, code: OutcomeErrorCode):
        self.code = code
        super().__init__(code.value)


def _fail(code):
    raise OutcomeError(code)


async def _provenance(
    session: AsyncSession, tenant_id: UUID, sources: tuple[PopulationProof, ...]
) -> set[tuple[UUID, int]] | None:
    """Verify all pinned observation/metadata bindings; return source/run identities.

    CI ingestion verified actual payload bytes and derived the completed-latest-
    attempt population. This observer rechecks the persisted projection and
    metadata, not the remote object bytes or independent deployment state.
    """
    identities = set()
    for proof in sources:
        connection = await session.scalar(
            select(SourceConnection)
            .where(
                SourceConnection.tenant_id == tenant_id,
                SourceConnection.id == proof.source_id,
                SourceConnection.asset_id == proof.asset_id,
                SourceConnection.provider == "github",
                ("github:" + SourceConnection.external_id) == proof.source_key,
            )
            .execution_options(populate_existing=True)
        )
        if connection is None or connection.status != "active":
            return None
        refs = {ref.observation_id: ref.payload_digest for ref in proof.population.evidence}
        if not refs:
            continue
        rows = (
            await session.execute(
                select(
                    Observation.id,
                    Observation.payload_digest,
                    Observation.source_event_id,
                    Observation.occurred_at,
                    Observation.observed_at,
                )
                .join(
                    ArtifactMetadata,
                    and_(
                        ArtifactMetadata.tenant_id == Observation.tenant_id,
                        ("artifact://" + ArtifactMetadata.storage_key) == Observation.payload_ref,
                        ("sha256:" + ArtifactMetadata.sha256) == Observation.payload_digest,
                    ),
                )
                .where(
                    Observation.tenant_id == tenant_id,
                    Observation.asset_id == proof.asset_id,
                    Observation.source_key == proof.source_key,
                    Observation.id.in_(refs),
                    Observation.event_type == "github.workflow_run.observed",
                    Observation.status == "accepted",
                    Observation.classification.in_(("internal", "public")),
                    ArtifactMetadata.classification.in_(("internal", "public")),
                )
                .with_for_update(read=True, of=(Observation, ArtifactMetadata))
            )
        ).all()
        if len(rows) != len(refs) or {row.id: row.payload_digest for row in rows} != refs:
            return None
        start = proof.collected_at - timedelta(days=WINDOWS[proof.population.window])
        for row in rows:
            try:
                kind, run_id, attempt, updated_at = row.source_event_id.split(":", 3)
                run_id = int(run_id)
                attempt = int(attempt)
                updated = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
            except (AttributeError, ValueError, OverflowError):
                return None
            identity = (proof.source_id, run_id)
            if (
                kind != "workflow_run"
                or run_id <= 0
                or attempt <= 0
                or identity in identities
                or updated.utcoffset() is None
                or row.occurred_at != updated
                or not start <= updated <= proof.collected_at
                or not updated <= row.observed_at <= proof.collected_at
            ):
                return None
            identities.add(identity)
    return identities


async def _collect(
    session: AsyncSession,
    tenant_id: UUID,
    assets: tuple[str, ...],
    window: str,
    *,
    now: datetime,
    stale_hours: int,
) -> tuple[PopulationProof, ...] | None:
    """Read the source+cursor in one DB statement to avoid mixing poll versions."""
    if window not in WINDOWS:
        return None
    asset_ids = tuple(UUID(value) for value in assets)
    rows = (
        await session.execute(
            select(SourceConnection, SourceCursor)
            .outerjoin(
                SourceCursor,
                and_(
                    SourceCursor.tenant_id == SourceConnection.tenant_id,
                    SourceCursor.source_key == ("github:" + SourceConnection.external_id),
                ),
            )
            .where(
                SourceConnection.tenant_id == tenant_id,
                SourceConnection.asset_id.in_(asset_ids),
                SourceConnection.provider == "github",
            )
            .order_by(SourceConnection.id)
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(rows) != len(asset_ids) or {source.asset_id for source, _ in rows} != set(asset_ids):
        return None
    sources = []
    for source, cursor in rows:
        if (
            source.status != "active"
            or source.access_mode != "read_only"
            or source.sync_status == "failed"
            or source.last_error_code is not None
            or source.last_sync_completed_at is None
            or not timedelta(0)
            <= now - source.last_sync_completed_at
            < timedelta(hours=stale_hours)
            or cursor is None
        ):
            return None
        try:
            snapshot = CISnapshot.model_validate(cursor.cursor["ci_metrics"])
            if (
                snapshot.collected_at != source.last_sync_completed_at
                or snapshot.covered_since is None
            ):
                return None
            population = next(
                (item for item in snapshot.populations if item.window == window), None
            )
            if population is None:
                return None
            sources.append(
                PopulationProof(
                    source_id=source.id,
                    asset_id=source.asset_id,
                    source_key=cursor.source_key,
                    collected_at=snapshot.collected_at,
                    covered_since=snapshot.covered_since,
                    population=population,
                    population_digest=contract_digest(population),
                )
            )
        except (ValidationError, KeyError, TypeError):
            return None
    result = tuple(sources)
    if sum(proof.total for proof in result) > MAX_POPULATION:
        return None
    if await _provenance(session, tenant_id, result) is None:
        return None
    return result


def _load_document(row, field, model):
    try:
        document = model.model_validate(getattr(row, field))
    except ValidationError:
        _fail(OutcomeErrorCode.INCONSISTENT)
    if contract_digest(document) != row.digest or (
        document.tenant_id,
        document.mission_id,
        document.plan_version,
    ) != (row.tenant_id, row.mission_id, row.plan_version):
        _fail(OutcomeErrorCode.INCONSISTENT)
    return document


def _scope_identity(sources):
    return {(s.source_id, s.asset_id, s.source_key) for s in sources}


async def _milestone(session, mission, baseline):
    events = tuple(
        await session.scalars(
            select(MissionEvent).where(
                MissionEvent.tenant_id == baseline.tenant_id,
                MissionEvent.mission_id == baseline.mission_id,
                MissionEvent.plan_version == baseline.plan_version,
                MissionEvent.previous_state == S.DELIVERING,
                MissionEvent.state == S.PENDING_OUTCOME,
            )
        )
    )
    if len(events) != 1:
        _fail(OutcomeErrorCode.INCONSISTENT)
    event = events[0]
    outbox = await session.scalar(
        select(OutboxEvent).where(
            OutboxEvent.tenant_id == baseline.tenant_id,
            OutboxEvent.id == event.id,
            OutboxEvent.aggregate_id == baseline.mission_id,
        )
    )
    if (
        event.event_type != "mission.state.pending_outcome"
        or not baseline.pinned_at < event.recorded_at
        or event.sequence > mission.row_version
        or event.spec_digest != baseline.mission_spec_digest
        or not mission.delivered_artifact_digest
        or event.artifact_digest != mission.delivered_artifact_digest
        or mission.verified_artifact_digest != mission.delivered_artifact_digest
        or outbox is None
        or outbox.aggregate_type != "mission"
        or outbox.aggregate_version != event.sequence
        or outbox.event_type != event.event_type
        or outbox.occurred_at != event.recorded_at
        or outbox.payload_digest != event.payload_digest
        or digest_tool_arguments(outbox.payload) != event.payload_digest
        or outbox.payload.get("artifact_digest") != event.artifact_digest
        or outbox.payload.get("spec_digest") != event.spec_digest
        or outbox.payload.get("state") != S.PENDING_OUTCOME
        or outbox.payload.get("previous_state") != S.DELIVERING
    ):
        _fail(OutcomeErrorCode.INCONSISTENT)
    return DeliveryMilestone(
        event_id=event.id,
        event_sequence=event.sequence,
        recorded_at=event.recorded_at,
        event_payload_digest=event.payload_digest,
        gate_evidence_digest=event.evidence_digest,
        delivered_artifact_digest=event.artifact_digest,
    )


class _OutcomeScope:
    """Shared transaction-scoped read boundary; no mutation authority."""

    def __init__(self, actor: Principal):
        self._actor = Principal.model_validate(actor.model_dump(mode="python"))

    async def _scope(self, session, mission_id):
        require_transaction(session)
        tenant = self._actor.tenant_id
        # Same tenant-first serialization as mission writes, including when
        # authority policy has not been provisioned.
        if (
            await session.scalar(
                select(Organization.id)
                .where(Organization.id == tenant)
                .with_for_update(key_share=True)
            )
            is None
        ):
            _fail(OutcomeErrorCode.NOT_FOUND)
        row = await session.scalar(
            select(Mission)
            .where(Mission.tenant_id == tenant, Mission.id == mission_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if row is None:
            _fail(OutcomeErrorCode.NOT_FOUND)
        mission = await get_mission(session, tenant_id=tenant, mission_id=mission_id)
        if mission is None:
            _fail(OutcomeErrorCode.INCONSISTENT)
        if self._actor.type is not PrincipalType.HUMAN_USER and (
            mission.warrant and mission.warrant.principal.id == self._actor.id
        ):
            _fail(OutcomeErrorCode.DENIED)
        goal = await session.scalar(
            select(Goal)
            .where(Goal.tenant_id == tenant, Goal.id == mission.spec.goal_id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        charter = await session.scalar(
            select(GoalVersion).where(
                GoalVersion.tenant_id == tenant,
                GoalVersion.goal_id == mission.spec.goal_id,
                GoalVersion.version == mission.spec.goal_version,
            )
        )
        if goal is None or charter is None:
            _fail(OutcomeErrorCode.INCONSISTENT)
        if self._actor.type is PrincipalType.HUMAN_USER:
            if goal.owner_id != self._actor.id:
                _fail(OutcomeErrorCode.DENIED)
        elif (
            self._actor.type is not PrincipalType.SERVICE_WORKER or goal.owner_id == self._actor.id
        ):
            _fail(OutcomeErrorCode.DENIED)
        if await active_member_role(session, tenant, goal.owner_id) is None:
            _fail(OutcomeErrorCode.DENIED)
        try:
            raw = GoalSpec.model_validate(charter.spec)
            spec = await _resolve_scope(session, GoalPrincipal(tenant, goal.owner_id), raw)
        except (GoalError, ValidationError):
            _fail(OutcomeErrorCode.DENIED)
        if (
            spec.asset_scope != raw.asset_scope
            or str(mission.spec.target.asset_id) not in spec.asset_scope
        ):
            _fail(OutcomeErrorCode.DENIED)
        # Recheck and hold the actual asset and ACL rows until commit.
        authorized = set(
            await session.scalars(
                text("""
                    SELECT a.id FROM identity.assets a
                    JOIN identity.asset_acl acl ON acl.tenant_id=a.tenant_id AND acl.asset_id=a.id
                    WHERE a.tenant_id=:tenant AND a.id=ANY(CAST(:assets AS uuid[]))
                        AND a.status='active' AND acl.principal_type='human_user'
                        AND acl.principal_id=:owner AND acl.permission IN ('read','repo_read','observe')
                    FOR SHARE OF a, acl
                """),
                {
                    "tenant": tenant,
                    "owner": goal.owner_id,
                    "assets": [UUID(a) for a in spec.asset_scope],
                },
            )
        )
        if authorized != {UUID(a) for a in spec.asset_scope}:
            _fail(OutcomeErrorCode.DENIED)
        return mission, goal, spec

    async def _baseline(self, session, mission):
        row = await session.get(
            OutcomeBaselineRow,
            (self._actor.tenant_id, mission.spec.id, mission.current_plan_version),
        )
        if row is None:
            return None
        baseline = _load_document(row, "baseline", OutcomeBaseline)
        if (
            row.pinned_at != baseline.pinned_at
            or baseline.mission_spec_digest != contract_digest(mission.spec)
            or baseline.goal_id != mission.spec.goal_id
            or baseline.goal_version != mission.spec.goal_version
        ):
            _fail(OutcomeErrorCode.INCONSISTENT)
        return baseline

    async def _bound_baseline(self, session, mission, spec):
        baseline = await self._baseline(session, mission)
        if baseline is not None and (
            baseline.goal_spec_digest != contract_digest(spec)
            or {str(source.asset_id) for source in baseline.sources} != set(spec.asset_scope)
        ):
            _fail(OutcomeErrorCode.INCONSISTENT)
        return baseline

    async def _recorded_report(self, session, mission, baseline, milestone):
        row = await session.get(
            OutcomeReportRow, (baseline.tenant_id, baseline.mission_id, baseline.plan_version)
        )
        if row is None:
            return None
        report = _load_document(row, "report", OutcomeReport)
        due = milestone.recorded_at + timedelta(days=WINDOWS[baseline.window])
        if (
            report.baseline_digest != contract_digest(baseline)
            or report.milestone != milestone
            or row.delivery_event_id != milestone.event_id
            or row.recorded_at != report.recorded_at
            or report.window != baseline.window
            or report.due_at != due
            or report.review_by != due + timedelta(hours=baseline.review_grace_hours)
            or (
                report.post_sources is not None
                and _scope_identity(report.post_sources) != _scope_identity(baseline.sources)
            )
        ):
            _fail(OutcomeErrorCode.INCONSISTENT)
        receipts = tuple(
            await session.scalars(
                select(AuditEvent)
                .where(
                    AuditEvent.tenant_id == baseline.tenant_id,
                    AuditEvent.actor == f"service_worker:{report.observer.id}",
                    AuditEvent.action == "outcome.observation.recorded",
                    AuditEvent.resource_type == "mission",
                    AuditEvent.resource_id == str(baseline.mission_id),
                    AuditEvent.correlation_id == baseline.mission_id,
                    AuditEvent.outcome == "recorded",
                    AuditEvent.created_at == report.recorded_at,
                )
                .limit(2)
            )
        )
        digest = contract_digest(report)
        if (
            len(receipts) != 1
            or receipts[0].details
            != {
                "plan_version": baseline.plan_version,
                "digest": digest,
            }
            or await database_clock(session) < report.recorded_at
        ):
            _fail(OutcomeErrorCode.INCONSISTENT)
        if mission.state is S.OUTCOME_INCONCLUSIVE:
            event = await session.scalar(
                select(MissionEvent).where(
                    MissionEvent.tenant_id == baseline.tenant_id,
                    MissionEvent.mission_id == baseline.mission_id,
                    MissionEvent.plan_version == baseline.plan_version,
                    MissionEvent.sequence == mission.row_version,
                    MissionEvent.previous_state == S.PENDING_OUTCOME,
                    MissionEvent.state == S.OUTCOME_INCONCLUSIVE,
                    MissionEvent.evidence_digest == digest,
                    MissionEvent.artifact_digest == milestone.delivered_artifact_digest,
                    MissionEvent.actor_id == report.observer.id,
                    MissionEvent.actor_type == PrincipalType.SERVICE_WORKER,
                )
            )
            if event is None:
                _fail(OutcomeErrorCode.INCONSISTENT)
        return report


class OutcomeObserver(_OutcomeScope):
    """Installed observer: may record telemetry and close an inconclusive outcome.

    Never certifies deployment, causal improvement, success, or safe stop.
    Authentication and configured identity must come from the installation.
    """

    def __init__(self, *, authenticated_principal: Principal, configured_principal: Principal):
        actor = Principal.model_validate(authenticated_principal.model_dump(mode="python"))
        configured = Principal.model_validate(configured_principal.model_dump(mode="python"))
        if actor != configured or actor.type is not PrincipalType.SERVICE_WORKER:
            _fail(OutcomeErrorCode.DENIED)
        super().__init__(actor)

    async def _audit(self, session, mission, action, digest, now):
        session.add(
            AuditEvent(
                id=uuid4(),
                tenant_id=self._actor.tenant_id,
                actor=f"service_worker:{self._actor.id}",
                action=action,
                resource_type="mission",
                resource_id=str(mission.spec.id),
                outcome="recorded",
                correlation_id=mission.spec.id,
                details={"plan_version": mission.current_plan_version, "digest": digest},
                created_at=now,
            )
        )
        await session.flush()

    async def pin_baseline(self, session: AsyncSession, *, mission_id: UUID) -> OutcomeBaseline:
        """Persist a fresh, complete CI population before execution starts."""
        require_transaction(session)
        async with session.begin_nested():
            mission, goal, spec = await self._scope(session, mission_id)
            prior = await self._bound_baseline(session, mission, spec)
            if prior is not None:
                return prior
            if (
                mission.state not in _PRE_EXECUTION
                or mission.started_at is not None
                or mission.delivered_artifact_digest is not None
                or goal.current_version != mission.spec.goal_version
                or goal.status != "active"
            ):
                _fail(OutcomeErrorCode.INVALID_STATE)
            outcome = mission.spec.outcome_measurement
            if outcome is None or outcome.observation_window not in WINDOWS:
                _fail(OutcomeErrorCode.UNSUPPORTED_METRIC)
            window = outcome.observation_window
            measures = {measure.id: measure for measure in spec.measures}
            targets = []
            for ref in outcome.metric_refs:
                measure = measures.get(ref)
                if (
                    measure is None
                    or measure.source != CI_SUCCESS_SOURCE
                    or measure.window != window
                ):
                    _fail(OutcomeErrorCode.UNSUPPORTED_METRIC)
                targets.append(
                    MetricTarget(id=ref, target=measure.target, min_samples=measure.min_sample_size)
                )
            now = await database_clock(session)
            stale = spec.escalation.stale_measurement_hours
            sources = await _collect(
                session, self._actor.tenant_id, spec.asset_scope, window, now=now, stale_hours=stale
            )
            if sources is None:
                _fail(OutcomeErrorCode.EVIDENCE_UNAVAILABLE)
            baseline = OutcomeBaseline(
                tenant_id=self._actor.tenant_id,
                mission_id=mission_id,
                goal_id=goal.id,
                goal_version=mission.spec.goal_version,
                plan_version=mission.current_plan_version,
                mission_spec_digest=contract_digest(mission.spec),
                goal_spec_digest=contract_digest(spec),
                observer=self._actor,
                pinned_at=now,
                window=window,
                stale_hours=stale,
                review_grace_hours=min(stale, 24),
                targets=tuple(targets),
                sources=sources,
            )
            digest = contract_digest(baseline)
            session.add(
                OutcomeBaselineRow(
                    tenant_id=baseline.tenant_id,
                    mission_id=mission_id,
                    plan_version=baseline.plan_version,
                    pinned_at=now,
                    baseline=baseline.model_dump(mode="json"),
                    digest=digest,
                )
            )
            await self._audit(session, mission, "outcome.baseline.pinned", digest, now)
            return baseline

    async def observe(self, session: AsyncSession, *, mission_id: UUID) -> ObservationProgress:
        """Only after the ledger milestone and full post window; immutable, idempotent.

        A missing deployment receipt is explicit. Recording a report alone
        never changes mission state. No effect size or uplift is computed.
        """
        require_transaction(session)
        async with session.begin_nested():
            mission, goal, spec = await self._scope(session, mission_id)
            baseline = await self._bound_baseline(session, mission, spec)
            if baseline is None:
                _fail(OutcomeErrorCode.BASELINE_MISSING)
            if mission.state in _PRE_EXECUTION or mission.state in {
                S.EXECUTING,
                S.VERIFYING,
                S.REPAIRING,
                S.READY_TO_DELIVER,
                S.WAITING_APPROVAL,
                S.DELIVERING,
                S.BLOCKED,
                S.WAITING_INPUT,
            }:
                return ObservationProgress(status=P.WAITING_DELIVERY)
            if mission.state not in {S.PENDING_OUTCOME, S.OUTCOME_INCONCLUSIVE}:
                _fail(OutcomeErrorCode.INVALID_STATE)
            milestone = await _milestone(session, mission, baseline)
            due = milestone.recorded_at + timedelta(days=WINDOWS[baseline.window])
            deadline = due + timedelta(hours=baseline.review_grace_hours)
            report = await self._recorded_report(session, mission, baseline, milestone)
            if report is not None:
                return ObservationProgress(
                    status=P.RECORDED, due_at=due, review_by=deadline, report=report
                )
            now = await database_clock(session)
            if now < due:
                return ObservationProgress(status=P.WAITING_WINDOW, due_at=due, review_by=deadline)
            reasons = [R.NO_CAUSAL_CONTROLS, R.DEPLOYMENT_RECEIPT_UNVERIFIED]
            pre_identities = await _provenance(session, baseline.tenant_id, baseline.sources)
            if pre_identities is None:
                reasons.append(R.BASELINE_PROVENANCE_UNAVAILABLE)
            if any(
                milestone.recorded_at - s.collected_at >= timedelta(hours=baseline.stale_hours)
                for s in baseline.sources
            ):
                reasons.append(R.BASELINE_STALE_AT_DELIVERY)
            if goal.current_version != baseline.goal_version:
                reasons.append(R.GOAL_VERSION_CHANGED)
            post = None
            if len(reasons) == 2:
                candidate = await _collect(
                    session,
                    baseline.tenant_id,
                    spec.asset_scope,
                    baseline.window,
                    now=now,
                    stale_hours=baseline.stale_hours,
                )
                if candidate and all(
                    due <= s.collected_at <= min(now, deadline) for s in candidate
                ):
                    post_identities = await _provenance(session, baseline.tenant_id, candidate)
                    if (
                        post_identities is None
                        or _scope_identity(candidate) != _scope_identity(baseline.sources)
                        or pre_identities.intersection(post_identities)
                    ):
                        reasons.append(R.POPULATION_CHANGED)
                    else:
                        post = candidate
                if post is None:
                    if now < deadline:
                        return ObservationProgress(
                            status=P.WAITING_EVIDENCE, due_at=due, review_by=deadline
                        )
                    if R.POPULATION_CHANGED not in reasons:
                        reasons.append(R.POST_EVIDENCE_UNAVAILABLE)
            minimum = max(target.min_samples for target in baseline.targets)
            if sum(s.total for s in baseline.sources) < minimum or (
                post is not None and sum(s.total for s in post) < minimum
            ):
                reasons.append(R.INSUFFICIENT_SAMPLES)
            report = OutcomeReport(
                tenant_id=baseline.tenant_id,
                mission_id=mission_id,
                plan_version=baseline.plan_version,
                baseline_digest=contract_digest(baseline),
                observer=self._actor,
                milestone=milestone,
                window=baseline.window,
                due_at=due,
                review_by=deadline,
                recorded_at=now,
                baseline_provenance_verified=pre_identities is not None,
                post_sources=post,
                reasons=tuple(reasons),
            )
            digest = contract_digest(report)
            session.add(
                OutcomeReportRow(
                    tenant_id=baseline.tenant_id,
                    mission_id=mission_id,
                    plan_version=baseline.plan_version,
                    delivery_event_id=milestone.event_id,
                    recorded_at=now,
                    report=report.model_dump(mode="json"),
                    digest=digest,
                )
            )
            await self._audit(session, mission, "outcome.observation.recorded", digest, now)
            return ObservationProgress(
                status=P.RECORDED, due_at=due, review_by=deadline, report=report
            )

    async def finalize_inconclusive(self, session: AsyncSession, *, mission_id: UUID) -> bool:
        """Only close the negative epistemic gate, from an actual observer receipt.

        Return false if still pending without a report or already finalized.
        No request-supplied report or gate facts are accepted.
        """
        require_transaction(session)
        async with session.begin_nested():
            mission, _, spec = await self._scope(session, mission_id)
            if mission.state not in {S.PENDING_OUTCOME, S.OUTCOME_INCONCLUSIVE}:
                _fail(OutcomeErrorCode.INVALID_STATE)
            baseline = await self._bound_baseline(session, mission, spec)
            if baseline is None:
                _fail(OutcomeErrorCode.BASELINE_MISSING)
            milestone = await _milestone(session, mission, baseline)
            report = await self._recorded_report(session, mission, baseline, milestone)
            if report is None:
                if mission.state is S.OUTCOME_INCONCLUSIVE:
                    _fail(OutcomeErrorCode.INCONSISTENT)
                return False
            digest = contract_digest(report)
            if report.observer != self._actor:
                _fail(OutcomeErrorCode.DENIED)
            if mission.state is S.OUTCOME_INCONCLUSIVE:
                return False
            actor = self._actor

            class InconclusiveGate:
                async def resolve(self, session, *, context, mission, command):
                    if (
                        context.operation is not MissionOperation.TRANSITION
                        or context.actor != actor
                        or context.mission_id != mission_id
                        or context.current_state is not S.PENDING_OUTCOME
                        or context.target_state is not S.OUTCOME_INCONCLUSIVE
                        or context.plan_version != baseline.plan_version
                        or context.spec_digest != baseline.mission_spec_digest
                        or mission.delivered_artifact_digest != milestone.delivered_artifact_digest
                    ):
                        return None
                    observed = await database_clock(session)
                    return TrustedGateFacts(
                        gate_id=uuid4(),
                        context_digest=context.digest,
                        observed_at=observed,
                        expires_at=observed + timedelta(seconds=30),
                        checks=(GateCheck.ACTOR_AUTHORIZED, GateCheck.OUTCOME_INCONCLUSIVE),
                        evidence_digest=digest,
                        artifact_digest=milestone.delivered_artifact_digest,
                    )

            await transition_mission(
                session,
                actor=actor,
                mission_id=mission_id,
                command=TransitionCommand(
                    operation_id=uuid5(mission_id, f"outcome-inconclusive:{digest}"),
                    expected_row_version=mission.row_version,
                    target=S.OUTCOME_INCONCLUSIVE,
                    reason=MissionReason.NO_OUTCOME_MEASUREMENT,
                ),
                resolver=InconclusiveGate(),
            )
            return True

    async def sweep(
        self,
        factory: async_sessionmaker[AsyncSession],
        *,
        after: UUID | None = None,
        limit: int = 25,
        finalize: bool = False,
    ) -> OutcomeSweep:
        """Scan a bounded tenant page of still-pending missions.

        Each observation uses its own transaction. Infrastructure failures
        propagate; domain failures are explicit and the cursor advances.
        A periodic caller must start a fresh scan after the final page.
        """
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("invalid outcome sweep limit")
        tenant = self._actor.tenant_id
        async with factory() as session:
            query = (
                select(Mission.id)
                .outerjoin(
                    OutcomeReportRow,
                    and_(
                        OutcomeReportRow.tenant_id == Mission.tenant_id,
                        OutcomeReportRow.mission_id == Mission.id,
                        OutcomeReportRow.plan_version == Mission.current_plan_version,
                    ),
                )
                .where(
                    Mission.tenant_id == tenant,
                    Mission.state == S.PENDING_OUTCOME,
                )
            )
            if not finalize:
                query = query.where(OutcomeReportRow.mission_id.is_(None))
            if after is not None:
                query = query.where(Mission.id > after)
            ids = tuple(await session.scalars(query.order_by(Mission.id).limit(limit + 1)))
        checked = reports = waiting_window = waiting_evidence = 0
        failures = []
        for mission_id in ids[:limit]:
            checked += 1
            try:
                async with factory.begin() as session:
                    progress = await self.observe(session, mission_id=mission_id)
                    if finalize and progress.status is P.RECORDED:
                        await self.finalize_inconclusive(session, mission_id=mission_id)
                if progress.status is P.RECORDED:
                    reports += 1
                elif progress.status is P.WAITING_WINDOW:
                    waiting_window += 1
                elif progress.status is P.WAITING_EVIDENCE:
                    waiting_evidence += 1
                else:
                    failures.append((mission_id, OutcomeErrorCode.INVALID_STATE))
            except OutcomeError as error:
                failures.append((mission_id, error.code))
            except MissionError:
                failures.append((mission_id, OutcomeErrorCode.INVALID_STATE))
        return OutcomeSweep(
            next_cursor=ids[limit - 1] if len(ids) > limit else None,
            checked=checked,
            reports=reports,
            waiting_window=waiting_window,
            waiting_evidence=waiting_evidence,
            failures=tuple(failures),
        )


async def read_outcome_summary(
    session: AsyncSession, *, actor: Principal, mission_id: UUID
) -> dict:
    """Owner-only historical summaries; no evidence bodies or worker authority.

    Recheck every asset of the immutable charter, including assets other than
    the mission target. A report is not a cached authorization decision.
    """
    if actor.type is not PrincipalType.HUMAN_USER:
        _fail(OutcomeErrorCode.DENIED)
    scope = _OutcomeScope(actor)
    mission, _, spec = await scope._scope(session, mission_id)
    baseline = await scope._bound_baseline(session, mission, spec)
    result = {
        "mission_id": str(mission_id),
        "plan_version": mission.current_plan_version,
        "mission_state": mission.state.value,
        "status": "NOT_REQUIRED"
        if mission.spec.outcome_measurement is None
        else "BASELINE_NOT_PINNED",
        "baseline": None,
        "report": None,
        "due_at": None,
        "review_by": None,
    }
    if baseline is None:
        return result
    if mission.spec.outcome_measurement is None:
        _fail(OutcomeErrorCode.INCONSISTENT)

    def counts(sources):
        return [
            {
                "asset_id": str(source.asset_id),
                "collected_at": source.collected_at.isoformat(),
                "covered_since": source.covered_since.isoformat(),
                "population_digest": source.population_digest,
                "total": source.total,
                "successful": source.successful,
            }
            for source in sources
        ]

    result["baseline"] = {
        "digest": contract_digest(baseline),
        "pinned_at": baseline.pinned_at.isoformat(),
        "window": baseline.window,
        "targets": [target.model_dump(mode="json") for target in baseline.targets],
        "sources": counts(baseline.sources),
        "provenance_available_now": await _provenance(session, baseline.tenant_id, baseline.sources)
        is not None,
    }
    if mission.state not in {S.PENDING_OUTCOME, S.OUTCOME_INCONCLUSIVE}:
        result["status"] = (
            "WAITING_DELIVERY"
            if mission.state
            in _PRE_EXECUTION
            | {
                S.EXECUTING,
                S.VERIFYING,
                S.REPAIRING,
                S.READY_TO_DELIVER,
                S.WAITING_APPROVAL,
                S.DELIVERING,
                S.BLOCKED,
                S.WAITING_INPUT,
            }
            else "NOT_OBSERVABLE"
        )
        return result
    milestone = await _milestone(session, mission, baseline)
    due = milestone.recorded_at + timedelta(days=WINDOWS[baseline.window])
    result["due_at"] = due.isoformat()
    result["review_by"] = (due + timedelta(hours=baseline.review_grace_hours)).isoformat()
    report = await scope._recorded_report(session, mission, baseline, milestone)
    if report is None:
        if mission.state is S.OUTCOME_INCONCLUSIVE:
            _fail(OutcomeErrorCode.INCONSISTENT)
        result["status"] = (
            "WAITING_WINDOW" if await database_clock(session) < due else "WAITING_EVIDENCE"
        )
        return result
    result["status"] = "RECORDED"
    result["report"] = {
        "status": report.status,
        "digest": contract_digest(report),
        "recorded_at": report.recorded_at.isoformat(),
        "reasons": [reason.value for reason in report.reasons],
        "baseline_provenance_verified": report.baseline_provenance_verified,
        "milestone": report.milestone.model_dump(mode="json"),
        "post_sources": counts(report.post_sources) if report.post_sources is not None else None,
        "post_provenance_available_now": await _provenance(
            session, baseline.tenant_id, report.post_sources
        )
        is not None
        if report.post_sources is not None
        else None,
    }
    return result
