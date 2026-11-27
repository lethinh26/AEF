"""Transactional, owner-scoped lab-only capability registry.

No production capability can be promoted or executed by this service. The
independent evaluator runs installed protected fixtures; callers never supply
experiment results, oracle content, runner callbacks, or source rights claims.
"""

from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID, uuid4

from aeo_contracts.capabilities import (
    CapabilityAction,
    CapabilityEvent,
    CapabilityManifest,
    CapabilityPlanPin,
    CapabilityProposal,
    CapabilityState,
    ExperimentReport,
    Suite,
)
from aeo_contracts.goals import GoalSpec
from aeo_contracts.governance import (
    Principal,
    PrincipalType,
    contract_digest,
    digest_tool_arguments,
)
from aeo_contracts.missions import MissionState
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from aeo_platform.authority import active_member_role, database_clock, require_transaction
from aeo_platform.capability_lab import development_digest, run_experiment, suite_pin
from aeo_platform.capability_models import (
    CapabilityEventRow,
    CapabilityExperimentRow,
    CapabilityFamilyRow,
    CapabilityPlanPinRow,
    CapabilityVersionRow,
)
from aeo_platform.goal_models import GoalVersion
from aeo_platform.mission_models import Mission
from aeo_platform.missions import get_mission
from aeo_platform.models import AuditEvent, Goal, Organization

A = CapabilityAction
S = CapabilityState
_MAX_EVENTS = 512
_MAX_VERSIONS = 64


class CapabilityErrorCode(StrEnum):
    DENIED = "capability_denied"
    NOT_FOUND = "capability_not_found"
    STALE = "capability_stale"
    CONFLICT = "capability_conflict"
    INVALID_STATE = "capability_invalid_state"
    INVALID_INPUT = "capability_invalid_input"
    EVIDENCE_UNAVAILABLE = "capability_evidence_unavailable"
    INCONSISTENT = "capability_inconsistent"


class CapabilityError(ValueError):
    def __init__(self, code: CapabilityErrorCode):
        self.code = code
        super().__init__(code.value)


def _fail(code):
    raise CapabilityError(code)


def _validated(model, value):
    try:
        return model.model_validate(value)
    except (ValidationError, ValueError, TypeError):
        _fail(CapabilityErrorCode.INCONSISTENT)


def _principal(value):
    try:
        return Principal.model_validate(value.model_dump(mode="python"))
    except (AttributeError, ValidationError):
        _fail(CapabilityErrorCode.DENIED)


def _semver(value):
    return tuple(int(part) for part in value.split("."))


def _input_digest(actor, action, revision, **arguments):
    if type(revision) is not int or not 0 <= revision < _MAX_EVENTS:
        _fail(CapabilityErrorCode.INVALID_INPUT)
    return digest_tool_arguments(
        {
            "actor": actor.model_dump(mode="json"),
            "action": action.value,
            "expected_revision": revision,
            **arguments,
        }
    )


@dataclass(frozen=True, slots=True)
class CapabilityChange:
    manifest: CapabilityManifest
    event: CapabilityEvent
    experiment: ExperimentReport | None = None


@dataclass(frozen=True, slots=True)
class CapabilityView:
    manifest: CapabilityManifest
    state: CapabilityState
    revision: int
    active_version: str | None


@dataclass(frozen=True, slots=True)
class _Scope:
    family: CapabilityFamilyRow
    goal: Goal
    charter: GoalSpec


@dataclass(frozen=True, slots=True)
class _History:
    events: tuple[CapabilityEvent, ...]
    states: dict[str, CapabilityState]
    active: str | None

    @property
    def revision(self):
        return len(self.events)

    def check_revision(self, expected):
        if type(expected) is not int or not 0 <= expected < _MAX_EVENTS:
            _fail(CapabilityErrorCode.INVALID_INPUT)
        if self.revision != expected:
            _fail(CapabilityErrorCode.STALE)

    def replay(self, operation_id, request_digest):
        if not isinstance(operation_id, UUID):
            _fail(CapabilityErrorCode.INVALID_INPUT)
        for event in self.events:
            if event.operation_id == operation_id:
                if event.request_digest != request_digest:
                    _fail(CapabilityErrorCode.CONFLICT)
                return event
        return None


async def _scope(session, actor, capability_id, *, proposal=None):
    require_transaction(session)
    # Tenant-first lock serializes even first registration, before a family row exists.
    if (
        await session.scalar(
            select(Organization.id)
            .where(Organization.id == actor.tenant_id, Organization.status == "active")
            .with_for_update(key_share=True)
        )
        is None
    ):
        _fail(CapabilityErrorCode.DENIED)
    family = await session.scalar(
        select(CapabilityFamilyRow)
        .where(
            CapabilityFamilyRow.tenant_id == actor.tenant_id,
            CapabilityFamilyRow.capability_id == capability_id,
        )
        .with_for_update()
    )
    if family is None and proposal is None:
        _fail(CapabilityErrorCode.NOT_FOUND)
    if family is not None:
        owner_id, goal_id, asset_id = family.owner_id, family.goal_id, family.asset_id
        if proposal is not None and (proposal.goal_id != goal_id or proposal.asset_id != asset_id):
            _fail(CapabilityErrorCode.DENIED)
    else:
        owner_id, goal_id, asset_id = actor.id, proposal.goal_id, proposal.asset_id
    if (
        actor.type is PrincipalType.HUMAN_USER
        and actor.id != owner_id
        or actor.type is PrincipalType.SERVICE_WORKER
        and actor.id == owner_id
        or actor.type not in {PrincipalType.HUMAN_USER, PrincipalType.SERVICE_WORKER}
    ):
        _fail(CapabilityErrorCode.DENIED)
    if await active_member_role(session, actor.tenant_id, owner_id) is None:
        _fail(CapabilityErrorCode.DENIED)
    goal = await session.scalar(
        select(Goal)
        .where(Goal.tenant_id == actor.tenant_id, Goal.id == goal_id, Goal.owner_id == owner_id)
        .with_for_update(read=True)
    )
    if goal is None:
        _fail(CapabilityErrorCode.DENIED)
    version = await session.scalar(
        select(GoalVersion)
        .where(
            GoalVersion.tenant_id == actor.tenant_id,
            GoalVersion.goal_id == goal.id,
            GoalVersion.version == goal.current_version,
        )
        .with_for_update(read=True)
    )
    if version is None:
        _fail(CapabilityErrorCode.INCONSISTENT)
    charter = _validated(GoalSpec, version.spec)
    if str(asset_id) not in charter.asset_scope:
        _fail(CapabilityErrorCode.DENIED)
    authorized = await session.scalar(
        text("""
            SELECT a.id FROM identity.assets a
            JOIN identity.asset_acl acl ON acl.tenant_id = a.tenant_id AND acl.asset_id = a.id
            WHERE a.tenant_id = :tenant AND a.id = :asset AND a.status = 'active'
              AND acl.principal_type = 'human_user' AND acl.principal_id = :owner
              AND acl.permission IN ('read','repo_read','observe')
            FOR SHARE OF a, acl
        """),
        {"tenant": actor.tenant_id, "asset": asset_id, "owner": owner_id},
    )
    if authorized != asset_id:
        _fail(CapabilityErrorCode.DENIED)
    if family is None:
        if actor.type is not PrincipalType.HUMAN_USER:
            _fail(CapabilityErrorCode.DENIED)
        family = CapabilityFamilyRow(
            tenant_id=actor.tenant_id,
            capability_id=capability_id,
            goal_id=goal_id,
            asset_id=asset_id,
            owner_id=owner_id,
            created_at=await database_clock(session),
        )
        session.add(family)
        await session.flush()
    return _Scope(family, goal, charter)


def _event_from_row(row):
    event = _validated(CapabilityEvent, row.event)
    if (
        event.tenant_id,
        event.capability_id,
        event.revision,
        event.operation_id,
        event.version,
        event.state,
        event.active_version,
        event.recorded_at,
    ) != (
        row.tenant_id,
        row.capability_id,
        row.revision,
        row.operation_id,
        row.version,
        row.state,
        row.active_version,
        row.recorded_at,
    ) or contract_digest(event) != row.digest:
        _fail(CapabilityErrorCode.INCONSISTENT)
    return event


async def _history(session, scope):
    family = scope.family
    rows = tuple(
        await session.scalars(
            select(CapabilityEventRow)
            .where(
                CapabilityEventRow.tenant_id == family.tenant_id,
                CapabilityEventRow.capability_id == family.capability_id,
            )
            .order_by(CapabilityEventRow.revision)
            .limit(_MAX_EVENTS + 1)
        )
    )
    if len(rows) > _MAX_EVENTS:
        _fail(CapabilityErrorCode.INCONSISTENT)
    versions = dict(
        (
            await session.execute(
                select(CapabilityVersionRow.version, CapabilityVersionRow.digest)
                .where(
                    CapabilityVersionRow.tenant_id == family.tenant_id,
                    CapabilityVersionRow.capability_id == family.capability_id,
                )
                .limit(_MAX_VERSIONS + 1)
            )
        ).all()
    )
    if len(versions) > _MAX_VERSIONS:
        _fail(CapabilityErrorCode.INCONSISTENT)
    states = {}
    events = []
    previous = active = None
    for index, row in enumerate(rows, 1):
        event = _event_from_row(row)
        if (
            event.revision != index
            or event.previous_digest != previous
            or versions.get(event.version) != event.manifest_digest
        ):
            _fail(CapabilityErrorCode.INCONSISTENT)
        before = states.get(event.version)
        worker_action = event.action in {A.EVALUATE, A.MONITOR}
        if worker_action:
            if (
                event.actor.type is not PrincipalType.SERVICE_WORKER
                or event.actor.id == family.owner_id
            ):
                _fail(CapabilityErrorCode.INCONSISTENT)
        elif event.actor.type is not PrincipalType.HUMAN_USER or event.actor.id != family.owner_id:
            _fail(CapabilityErrorCode.INCONSISTENT)
        if event.action is A.REGISTER:
            valid = before is None and event.state is S.CANDIDATE and event.reason == "registered"
        elif event.action is A.EVALUATE:
            valid = (
                before is S.CANDIDATE
                and event.state is S.LAB_EVALUATED
                and event.reason == "evaluated"
                and event.experiment_digest is not None
            )
        elif event.action is A.ACTIVATE_PILOT:
            valid = (
                before is S.LAB_EVALUATED
                and event.state is S.PILOT
                and event.reason == "human_pilot"
                and event.experiment_digest is not None
            )
            active = event.version
        elif event.action is A.MONITOR:
            valid = (
                before is S.PILOT
                and event.experiment_digest is not None
                and (
                    event.state is S.PILOT
                    and event.reason == "monitor_passed"
                    or event.state is S.QUARANTINED
                    and event.reason == "monitor_regression"
                )
            )
            if event.state is S.QUARANTINED and active == event.version:
                active = None
        elif event.action is A.ROLLBACK:
            valid = (
                before is S.PILOT
                and event.state is S.PILOT
                and event.reason == "human_rollback"
                and event.experiment_digest is not None
                and active is None
            )
            active = event.version
        elif event.action is A.QUARANTINE:
            valid = (
                before in {S.CANDIDATE, S.LAB_EVALUATED, S.PILOT, S.DEPRECATED}
                and event.state is S.QUARANTINED
                and event.reason == "operator_stop"
            )
            if active == event.version:
                active = None
        elif event.action is A.DEPRECATE:
            valid = (
                before is S.PILOT and event.state is S.DEPRECATED and event.reason == "deprecated"
            )
            if active == event.version:
                active = None
        elif event.action is A.RETIRE:
            valid = (
                before in {S.CANDIDATE, S.LAB_EVALUATED, S.QUARANTINED, S.DEPRECATED}
                and event.state is S.RETIRED
                and event.reason == "retired"
            )
        else:
            valid = False
        if not valid or event.active_version != active:
            _fail(CapabilityErrorCode.INCONSISTENT)
        states[event.version] = event.state
        events.append(event)
        previous = row.digest
    if set(states) != set(versions) or (active is not None and states.get(active) is not S.PILOT):
        _fail(CapabilityErrorCode.INCONSISTENT)
    return _History(tuple(events), states, active)


async def _manifest(session, scope, version):
    family = scope.family
    row = await session.get(CapabilityVersionRow, (family.tenant_id, family.capability_id, version))
    if row is None:
        _fail(CapabilityErrorCode.NOT_FOUND)
    manifest = _validated(CapabilityManifest, row.manifest)
    if (
        manifest.tenant_id != family.tenant_id
        or manifest.owner_id != family.owner_id
        or manifest.proposal.capability_id != family.capability_id
        or manifest.proposal.goal_id != family.goal_id
        or manifest.proposal.asset_id != family.asset_id
        or manifest.proposal.version != version
        or manifest.created_at != row.created_at
        or contract_digest(manifest) != row.digest
    ):
        _fail(CapabilityErrorCode.INCONSISTENT)
    return manifest


def _current_manifest(scope, manifest):
    if (
        scope.goal.status != "active"
        or manifest.goal_version != scope.goal.current_version
        or manifest.goal_spec_digest != contract_digest(scope.charter)
    ):
        _fail(CapabilityErrorCode.STALE)
    try:
        if (
            manifest.development != suite_pin(Suite.DEVELOPMENT)
            or manifest.heldout != suite_pin(Suite.HELDOUT)
            or manifest.monitor != suite_pin(Suite.MONITOR)
            or manifest.development_trace_digest
            != development_digest(manifest.proposal.procedure, manifest.development)
        ):
            _fail(CapabilityErrorCode.EVIDENCE_UNAVAILABLE)
    except OSError:
        _fail(CapabilityErrorCode.EVIDENCE_UNAVAILABLE)


async def _report(session, manifest, suite):
    row = await session.get(
        CapabilityExperimentRow,
        (
            manifest.tenant_id,
            manifest.proposal.capability_id,
            manifest.proposal.version,
            suite.value,
        ),
    )
    if row is None:
        _fail(CapabilityErrorCode.EVIDENCE_UNAVAILABLE)
    report = _validated(ExperimentReport, row.report)
    expected = manifest.heldout if suite is Suite.HELDOUT else manifest.monitor
    if (
        report.id != row.id
        or report.recorded_at != row.recorded_at
        or report.tenant_id != manifest.tenant_id
        or report.capability_id != manifest.proposal.capability_id
        or report.version != manifest.proposal.version
        or report.manifest_digest != contract_digest(manifest)
        or report.evaluator.id == manifest.owner_id
        or report.suite != expected
        or report.candidate != manifest.proposal.procedure
        or contract_digest(report) != row.digest
    ):
        _fail(CapabilityErrorCode.INCONSISTENT)
    return report


def _recheck_experiment(manifest, report):
    # Deterministic installed runner independently reproduces every pair;
    # a forged report with self-consistent hashes cannot satisfy a gate.
    try:
        expected = run_experiment(
            manifest, suite=report.suite.suite, evaluator=report.evaluator, now=report.recorded_at
        )
    except (ValueError, OSError):
        _fail(CapabilityErrorCode.EVIDENCE_UNAVAILABLE)
    if expected.model_copy(update={"id": report.id}) != report:
        _fail(CapabilityErrorCode.INCONSISTENT)


async def _pilot_evidence(session, history, manifest):
    """Recheck the exact held-out report and any recorded monitor before reuse."""
    if history.revision >= _MAX_EVENTS:
        _fail(CapabilityErrorCode.DENIED)
    version = manifest.proposal.version
    for suite, action in ((Suite.HELDOUT, A.EVALUATE), (Suite.MONITOR, A.MONITOR)):
        events = tuple(e for e in history.events if e.version == version and e.action is action)
        if suite is Suite.MONITOR and not events:
            continue
        if len(events) != 1:
            _fail(CapabilityErrorCode.INCONSISTENT)
        report = await _report(session, manifest, suite)
        _recheck_experiment(manifest, report)
        if (
            not report.passed_gate
            or events[0].experiment_digest != contract_digest(report)
            or events[0].actor != report.evaluator
        ):
            _fail(CapabilityErrorCode.DENIED)


async def _append(
    session,
    scope,
    history,
    manifest,
    *,
    actor,
    operation_id,
    request_digest,
    action,
    state,
    active,
    reason,
    experiment=None,
):
    if not isinstance(operation_id, UUID) or history.revision >= _MAX_EVENTS:
        _fail(CapabilityErrorCode.INVALID_INPUT)
    now = await database_clock(session)
    event = CapabilityEvent(
        tenant_id=actor.tenant_id,
        capability_id=scope.family.capability_id,
        revision=history.revision + 1,
        operation_id=operation_id,
        version=manifest.proposal.version,
        actor=actor,
        action=action,
        state=state,
        active_version=active,
        manifest_digest=contract_digest(manifest),
        request_digest=request_digest,
        previous_digest=contract_digest(history.events[-1]) if history.events else None,
        experiment_digest=contract_digest(experiment) if experiment else None,
        reason=reason,
        recorded_at=now,
    )
    digest = contract_digest(event)
    session.add(
        CapabilityEventRow(
            tenant_id=event.tenant_id,
            capability_id=event.capability_id,
            revision=event.revision,
            operation_id=event.operation_id,
            version=event.version,
            state=event.state.value,
            active_version=event.active_version,
            event=event.model_dump(mode="json"),
            digest=digest,
            recorded_at=now,
        )
    )
    session.add(
        AuditEvent(
            id=uuid4(),
            tenant_id=event.tenant_id,
            actor=f"{actor.type.value}:{actor.id}",
            action=f"capability.{event.action.value}",
            resource_type="capability",
            resource_id=event.capability_id,
            outcome="recorded",
            reason_code=event.reason,
            correlation_id=operation_id,
            details={
                "revision": event.revision,
                "event_digest": digest,
                "manifest_digest": event.manifest_digest,
                "experiment_digest": event.experiment_digest,
            },
            created_at=now,
        )
    )
    await session.flush()
    return CapabilityChange(manifest, event, experiment)


async def _replay(session, scope, event):
    manifest = await _manifest(session, scope, event.version)
    if contract_digest(manifest) != event.manifest_digest:
        _fail(CapabilityErrorCode.INCONSISTENT)
    experiment = None
    if event.experiment_digest:
        suite = Suite.MONITOR if event.action in {A.MONITOR, A.ROLLBACK} else Suite.HELDOUT
        experiment = await _report(session, manifest, suite)
        if contract_digest(experiment) != event.experiment_digest:
            _fail(CapabilityErrorCode.INCONSISTENT)
    return CapabilityChange(manifest, event, experiment)


class CapabilityRegistry:
    """Owner operations. Authentication is supplied by the trusted caller."""

    def __init__(self, *, authenticated_principal: Principal):
        self._actor = _principal(authenticated_principal)
        if self._actor.type is not PrincipalType.HUMAN_USER:
            _fail(CapabilityErrorCode.DENIED)

    async def register(
        self,
        session: AsyncSession,
        *,
        proposal: CapabilityProposal,
        expected_revision: int,
        operation_id: UUID,
    ) -> CapabilityChange:
        require_transaction(session)
        try:
            proposal = CapabilityProposal.model_validate(proposal.model_dump(mode="json"))
        except (AttributeError, ValidationError):
            _fail(CapabilityErrorCode.INVALID_INPUT)
        request = _input_digest(
            self._actor, A.REGISTER, expected_revision, proposal=proposal.model_dump(mode="json")
        )
        async with session.begin_nested():
            scope = await _scope(session, self._actor, proposal.capability_id, proposal=proposal)
            history = await _history(session, scope)
            if replay := history.replay(operation_id, request):
                return await _replay(session, scope, replay)
            history.check_revision(expected_revision)
            if scope.goal.status != "active":
                _fail(CapabilityErrorCode.DENIED)
            if proposal.version in history.states or len(history.states) >= _MAX_VERSIONS:
                _fail(CapabilityErrorCode.CONFLICT)
            if history.states:
                latest = max(map(_semver, history.states))
                if _semver(proposal.version) <= latest or _semver(proposal.version)[0] != latest[0]:
                    _fail(CapabilityErrorCode.CONFLICT)
            now = await database_clock(session)
            development = suite_pin(Suite.DEVELOPMENT)
            manifest = CapabilityManifest(
                tenant_id=self._actor.tenant_id,
                owner_id=self._actor.id,
                proposal=proposal,
                goal_version=scope.goal.current_version,
                goal_spec_digest=contract_digest(scope.charter),
                created_at=now,
                development=development,
                development_trace_digest=development_digest(proposal.procedure, development),
                heldout=suite_pin(Suite.HELDOUT),
                monitor=suite_pin(Suite.MONITOR),
            )
            session.add(
                CapabilityVersionRow(
                    tenant_id=manifest.tenant_id,
                    capability_id=proposal.capability_id,
                    version=proposal.version,
                    manifest=manifest.model_dump(mode="json"),
                    digest=contract_digest(manifest),
                    created_at=now,
                )
            )
            await session.flush()
            return await _append(
                session,
                scope,
                history,
                manifest,
                actor=self._actor,
                operation_id=operation_id,
                request_digest=request,
                action=A.REGISTER,
                state=S.CANDIDATE,
                active=history.active,
                reason="registered",
            )

    async def view(
        self, session: AsyncSession, *, capability_id: str, version: str
    ) -> CapabilityView:
        require_transaction(session)
        scope = await _scope(session, self._actor, capability_id)
        history = await _history(session, scope)
        manifest = await _manifest(session, scope, version)
        state = history.states.get(version)
        if state is None:
            _fail(CapabilityErrorCode.INCONSISTENT)
        return CapabilityView(manifest, state, history.revision, history.active)

    async def experiment(
        self, session: AsyncSession, *, capability_id: str, version: str, suite: Suite
    ) -> ExperimentReport:
        require_transaction(session)
        if not isinstance(suite, Suite) or suite not in {Suite.HELDOUT, Suite.MONITOR}:
            _fail(CapabilityErrorCode.INVALID_INPUT)
        scope = await _scope(session, self._actor, capability_id)
        history = await _history(session, scope)
        manifest = await _manifest(session, scope, version)
        report = await _report(session, manifest, suite)
        action = A.EVALUATE if suite is Suite.HELDOUT else A.MONITOR
        if not any(
            e.version == version
            and e.action is action
            and e.actor == report.evaluator
            and e.experiment_digest == contract_digest(report)
            for e in history.events
        ):
            _fail(CapabilityErrorCode.INCONSISTENT)
        return report

    async def change(
        self,
        session: AsyncSession,
        *,
        capability_id: str,
        version: str,
        action: CapabilityAction,
        expected_revision: int,
        expected_manifest_digest: str,
        operation_id: UUID,
        expected_experiment_digest: str | None = None,
    ) -> CapabilityChange:
        """Explicit owner decision with CAS and exact evidence binding."""
        require_transaction(session)
        if not isinstance(action, A) or action not in {
            A.ACTIVATE_PILOT,
            A.ROLLBACK,
            A.QUARANTINE,
            A.DEPRECATE,
            A.RETIRE,
        }:
            _fail(CapabilityErrorCode.INVALID_INPUT)
        request = _input_digest(
            self._actor,
            action,
            expected_revision,
            capability_id=capability_id,
            version=version,
            manifest_digest=expected_manifest_digest,
            experiment_digest=expected_experiment_digest,
        )
        async with session.begin_nested():
            scope = await _scope(session, self._actor, capability_id)
            history = await _history(session, scope)
            if replay := history.replay(operation_id, request):
                return await _replay(session, scope, replay)
            history.check_revision(expected_revision)
            manifest = await _manifest(session, scope, version)
            if expected_manifest_digest != contract_digest(manifest):
                _fail(CapabilityErrorCode.STALE)
            before, active = history.states.get(version), history.active
            experiment = None
            if action in {A.ACTIVATE_PILOT, A.ROLLBACK}:
                _current_manifest(scope, manifest)
                suite = Suite.HELDOUT if action is A.ACTIVATE_PILOT else Suite.MONITOR
                experiment = await _report(session, manifest, suite)
                _recheck_experiment(manifest, experiment)
                if (
                    expected_experiment_digest != contract_digest(experiment)
                    or not experiment.passed_gate
                    or not any(
                        e.version == version
                        and e.experiment_digest == expected_experiment_digest
                        and e.action is (A.EVALUATE if suite is Suite.HELDOUT else A.MONITOR)
                        and e.actor == experiment.evaluator
                        for e in history.events
                    )
                ):
                    _fail(CapabilityErrorCode.EVIDENCE_UNAVAILABLE)
                if action is A.ACTIVATE_PILOT and before is S.LAB_EVALUATED:
                    if active is not None and _semver(version) <= _semver(active):
                        _fail(CapabilityErrorCode.INVALID_STATE)
                    state, reason = S.PILOT, "human_pilot"
                elif action is A.ROLLBACK and before is S.PILOT and active is None:
                    newer = any(
                        e.state is S.QUARANTINED and _semver(e.version) > _semver(version)
                        for e in history.events
                    )
                    if not newer:
                        _fail(CapabilityErrorCode.INVALID_STATE)
                    await _pilot_evidence(session, history, manifest)
                    state, reason = S.PILOT, "human_rollback"
                else:
                    _fail(CapabilityErrorCode.INVALID_STATE)
                active = version
            else:
                if expected_experiment_digest is not None:
                    _fail(CapabilityErrorCode.INVALID_INPUT)
                if action is A.QUARANTINE and before in {
                    S.CANDIDATE,
                    S.LAB_EVALUATED,
                    S.PILOT,
                    S.DEPRECATED,
                }:
                    state, reason = S.QUARANTINED, "operator_stop"
                elif action is A.DEPRECATE and before is S.PILOT:
                    state, reason = S.DEPRECATED, "deprecated"
                elif action is A.RETIRE and before in {
                    S.CANDIDATE,
                    S.LAB_EVALUATED,
                    S.QUARANTINED,
                    S.DEPRECATED,
                }:
                    state, reason = S.RETIRED, "retired"
                else:
                    _fail(CapabilityErrorCode.INVALID_STATE)
                if active == version:
                    active = None
            return await _append(
                session,
                scope,
                history,
                manifest,
                actor=self._actor,
                operation_id=operation_id,
                request_digest=request,
                action=action,
                state=state,
                active=active,
                reason=reason,
                experiment=experiment,
            )

    async def _mission(self, session, scope, mission_id, plan_version):
        if not isinstance(mission_id, UUID) or type(plan_version) is not int or plan_version < 1:
            _fail(CapabilityErrorCode.INVALID_INPUT)
        family = scope.family
        row = await session.scalar(
            select(Mission)
            .where(
                Mission.tenant_id == family.tenant_id,
                Mission.id == mission_id,
                Mission.goal_id == family.goal_id,
                Mission.asset_id == family.asset_id,
            )
            .with_for_update()
        )
        if row is None:
            _fail(CapabilityErrorCode.NOT_FOUND)
        mission = await get_mission(session, tenant_id=family.tenant_id, mission_id=mission_id)
        if mission is None or mission.current_plan_version != plan_version:
            _fail(CapabilityErrorCode.STALE)
        return mission

    async def _resolve_pin(self, session, scope, history, mission, row):
        pin = _validated(CapabilityPlanPin, row.pin)
        manifest = await _manifest(session, scope, row.version)
        if (
            pin.tenant_id != scope.family.tenant_id
            or pin.capability_id != scope.family.capability_id
            or pin.mission_id != mission.spec.id
            or pin.plan_version != mission.current_plan_version
            or pin.owner_id != scope.family.owner_id
            or pin.version != row.version
            or pin.pinned_at != row.pinned_at
            or contract_digest(pin) != row.digest
            or pin.mission_spec_digest != contract_digest(mission.spec)
            or pin.manifest_digest != contract_digest(manifest)
            or mission.spec.goal_version != manifest.goal_version
        ):
            _fail(CapabilityErrorCode.INCONSISTENT)
        if history.states.get(pin.version) is not S.PILOT:
            _fail(CapabilityErrorCode.DENIED)
        _current_manifest(scope, manifest)
        await _pilot_evidence(session, history, manifest)
        if not any(
            e.version == pin.version
            and e.action in {A.ACTIVATE_PILOT, A.ROLLBACK}
            and e.state is S.PILOT
            and e.recorded_at <= pin.pinned_at
            and contract_digest(e) == pin.pilot_event_digest
            for e in history.events
        ):
            _fail(CapabilityErrorCode.INCONSISTENT)
        return pin

    async def pin_plan(
        self,
        session: AsyncSession,
        *,
        capability_id: str,
        mission_id: UUID,
        plan_version: int,
        expected_revision: int,
        expected_manifest_digest: str,
    ) -> CapabilityPlanPin:
        """Immutable lab association only: no mission plan mutation or runtime permission."""
        require_transaction(session)
        if type(plan_version) is not int or plan_version < 1:
            _fail(CapabilityErrorCode.INVALID_INPUT)
        async with session.begin_nested():
            scope = await _scope(session, self._actor, capability_id)
            history = await _history(session, scope)
            mission = await self._mission(session, scope, mission_id, plan_version)
            key = (scope.family.tenant_id, capability_id, mission_id, plan_version)
            row = await session.get(CapabilityPlanPinRow, key)
            if row:
                pin = await self._resolve_pin(session, scope, history, mission, row)
                if pin.manifest_digest != expected_manifest_digest:
                    _fail(CapabilityErrorCode.CONFLICT)
                return pin
            history.check_revision(expected_revision)
            if (
                history.active is None
                or mission.started_at is not None
                or mission.state
                not in {
                    MissionState.PROPOSED,
                    MissionState.ELIGIBILITY_CHECK,
                    MissionState.APPROVED,
                    MissionState.RESERVING,
                    MissionState.PLANNING,
                }
            ):
                _fail(CapabilityErrorCode.INVALID_STATE)
            manifest = await _manifest(session, scope, history.active)
            _current_manifest(scope, manifest)
            if (
                contract_digest(manifest) != expected_manifest_digest
                or mission.spec.goal_version != manifest.goal_version
            ):
                _fail(CapabilityErrorCode.STALE)
            pilot = next(
                (
                    e
                    for e in reversed(history.events)
                    if e.version == history.active and e.action in {A.ACTIVATE_PILOT, A.ROLLBACK}
                ),
                None,
            )
            if pilot is None or history.states[history.active] is not S.PILOT:
                _fail(CapabilityErrorCode.INCONSISTENT)
            await _pilot_evidence(session, history, manifest)
            now = await database_clock(session)
            pin = CapabilityPlanPin(
                tenant_id=scope.family.tenant_id,
                capability_id=capability_id,
                mission_id=mission_id,
                plan_version=plan_version,
                mission_spec_digest=contract_digest(mission.spec),
                version=history.active,
                manifest_digest=contract_digest(manifest),
                pilot_event_digest=contract_digest(pilot),
                owner_id=scope.family.owner_id,
                pinned_at=now,
            )
            session.add(
                CapabilityPlanPinRow(
                    tenant_id=pin.tenant_id,
                    capability_id=capability_id,
                    mission_id=mission_id,
                    plan_version=plan_version,
                    version=pin.version,
                    pin=pin.model_dump(mode="json"),
                    digest=contract_digest(pin),
                    pinned_at=now,
                )
            )
            session.add(
                AuditEvent(
                    id=uuid4(),
                    tenant_id=pin.tenant_id,
                    actor=f"human_user:{pin.owner_id}",
                    action="capability.plan_pin",
                    resource_type="capability",
                    resource_id=capability_id,
                    outcome="recorded",
                    correlation_id=mission_id,
                    details={"pin_digest": contract_digest(pin), "plan_version": plan_version},
                    created_at=now,
                )
            )
            await session.flush()
            return pin

    async def resolve_plan_pin(
        self, session: AsyncSession, *, capability_id: str, mission_id: UUID, plan_version: int
    ) -> CapabilityPlanPin:
        require_transaction(session)
        scope = await _scope(session, self._actor, capability_id)
        history = await _history(session, scope)
        mission = await self._mission(session, scope, mission_id, plan_version)
        row = await session.get(
            CapabilityPlanPinRow, (scope.family.tenant_id, capability_id, mission_id, plan_version)
        )
        if row is None:
            _fail(CapabilityErrorCode.NOT_FOUND)
        return await self._resolve_pin(session, scope, history, mission, row)


class IndependentCapabilityEvaluator:
    """Installed evaluator identity. It cannot register or promote capabilities."""

    def __init__(self, *, authenticated_principal: Principal, configured_principal: Principal):
        actor = _principal(authenticated_principal)
        configured = _principal(configured_principal)
        if actor != configured or actor.type is not PrincipalType.SERVICE_WORKER:
            _fail(CapabilityErrorCode.DENIED)
        self._actor = actor

    async def evaluate(
        self,
        session: AsyncSession,
        *,
        capability_id: str,
        version: str,
        suite: Suite,
        expected_revision: int,
        expected_manifest_digest: str,
        operation_id: UUID,
    ) -> CapabilityChange:
        require_transaction(session)
        if not isinstance(suite, Suite) or suite not in {Suite.HELDOUT, Suite.MONITOR}:
            _fail(CapabilityErrorCode.INVALID_INPUT)
        action = A.EVALUATE if suite is Suite.HELDOUT else A.MONITOR
        request = _input_digest(
            self._actor,
            action,
            expected_revision,
            capability_id=capability_id,
            version=version,
            manifest_digest=expected_manifest_digest,
        )
        async with session.begin_nested():
            scope = await _scope(session, self._actor, capability_id)
            history = await _history(session, scope)
            if replay := history.replay(operation_id, request):
                return await _replay(session, scope, replay)
            history.check_revision(expected_revision)
            manifest = await _manifest(session, scope, version)
            _current_manifest(scope, manifest)
            if contract_digest(manifest) != expected_manifest_digest:
                _fail(CapabilityErrorCode.STALE)
            before = history.states.get(version)
            if (
                suite is Suite.HELDOUT
                and before is not S.CANDIDATE
                or suite is Suite.MONITOR
                and before is not S.PILOT
            ):
                _fail(CapabilityErrorCode.INVALID_STATE)
            if await session.get(
                CapabilityExperimentRow, (manifest.tenant_id, capability_id, version, suite.value)
            ):
                _fail(CapabilityErrorCode.CONFLICT)
            try:
                report = run_experiment(
                    manifest, suite=suite, evaluator=self._actor, now=await database_clock(session)
                )
            except (ValueError, OSError):
                _fail(CapabilityErrorCode.EVIDENCE_UNAVAILABLE)
            session.add(
                CapabilityExperimentRow(
                    tenant_id=manifest.tenant_id,
                    capability_id=capability_id,
                    version=version,
                    suite=suite.value,
                    id=report.id,
                    report=report.model_dump(mode="json"),
                    digest=contract_digest(report),
                    recorded_at=report.recorded_at,
                )
            )
            await session.flush()
            active = history.active
            if suite is Suite.HELDOUT:
                state, reason = S.LAB_EVALUATED, "evaluated"
            elif report.passed_gate:
                state, reason = S.PILOT, "monitor_passed"
            else:
                state, reason = S.QUARANTINED, "monitor_regression"
                if active == version:
                    active = None
            return await _append(
                session,
                scope,
                history,
                manifest,
                actor=self._actor,
                operation_id=operation_id,
                request_digest=request,
                action=action,
                state=state,
                active=active,
                reason=reason,
                experiment=report,
            )
