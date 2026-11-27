"""Opt-in, disposable PostgreSQL verification of the mission state foundation.

The resolver below is a synthetic test double, not production authorization.
"""

import asyncio
import os
from dataclasses import dataclass
from datetime import date
from uuid import UUID, uuid4

import pytest
from aeo_contracts.goals import GoalSpec
from aeo_contracts.governance import Principal, PrincipalType, WarrantStatus, digest_tool_arguments
from aeo_contracts.missions import (
    CheckpointCommand,
    CreateMissionCommand,
    EvidenceResult,
    ExternalEffect,
    ExternalState,
    GateCheck,
    MissionOperation,
    MissionState,
    ReviseMissionCommand,
    TransitionCommand,
)
from aeo_platform.goal_models import GoalVersion
from aeo_platform.mission_lifecycle import MissionError, MissionErrorCode
from aeo_platform.mission_models import Mission, MissionCheckpoint, MissionEvent, MissionVersion
from aeo_platform.missions import (
    create_mission,
    get_mission,
    get_mission_version,
    list_mission_checkpoints,
    list_mission_events,
    record_mission_checkpoint,
    revise_proposed_mission,
    transition_mission,
)
from aeo_platform.models import Asset, AuditEvent, Goal, Organization, OutboxEvent, User
from mission_test_fixtures import (
    ARTIFACT,
    EVIDENCE,
    FAILURE,
    OTHER,
    basic_gate,
    facts_for,
    policy_decision,
    report,
    sample_actor,
    sample_checkpoint,
    sample_spec,
    sample_warrant,
)
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

DATABASE_URL = os.getenv("AEO_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not DATABASE_URL, reason="Set AEO_TEST_DATABASE_URL to a disposable migrated PostgreSQL DB"
)
S = MissionState
G = GateCheck


class FixtureGate:
    def __init__(self):
        self.drop = None
        self.unavailable = False
        self.bad_binding = False
        self.fail_verification = False
        self.marker_id = None

    async def resolve(self, session, *, context, mission, command):
        if self.unavailable:
            return None
        now = await session.scalar(select(func.clock_timestamp()))
        if self.marker_id:
            session.add(
                AuditEvent(
                    id=self.marker_id,
                    tenant_id=context.tenant_id,
                    actor="test:gate",
                    action="test.gate.marker",
                    resource_type="mission",
                    resource_id=str(context.mission_id),
                    outcome="test",
                    correlation_id=context.mission_id,
                    details={},
                )
            )
            await session.flush()
        if context.operation is MissionOperation.CHECKPOINT:
            facts = basic_gate(context, now, checks=(G.ACTOR_AUTHORIZED, G.CHECKPOINT_VERIFIED))
        elif context.operation is not MissionOperation.TRANSITION:
            facts = basic_gate(context, now)
        else:
            target = command.target
            artifact = (
                mission.checkpoint.checkpoint.artifact_digest
                if target is S.VERIFYING and mission.checkpoint
                else mission.verified_artifact_digest
                or mission.candidate_artifact_digest
                or ARTIFACT
            )
            facts = facts_for(mission, target, now=now, context=context, artifact_digest=artifact)
            if mission.state is S.ELIGIBILITY_CHECK and target in {
                S.APPROVED,
                S.REJECTED,
                S.NEEDS_EVIDENCE,
            }:
                warrant = sample_warrant(
                    mission.spec, version=mission.current_plan_version, now=now
                )
                decision = policy_decision(
                    mission.spec,
                    context.actor,
                    warrant,
                    now,
                    active=target is not S.REJECTED,
                    fresh=target is not S.NEEDS_EVIDENCE,
                )
                facts = facts.model_copy(
                    update={
                        "warrant": warrant
                        if target is S.APPROVED
                        else warrant.model_copy(update={"status": WarrantStatus.PROPOSED}),
                        "eligibility_decision": decision,
                        "policy_decision_id": decision.decision_id,
                    }
                )
            if mission.state is S.VERIFYING and target in {
                S.REPAIRING,
                S.READY_TO_DELIVER,
                S.FAILED,
            }:
                failed = self.fail_verification or target in {S.REPAIRING, S.FAILED}
                verification = report(
                    mission,
                    EvidenceResult.FAIL if failed else EvidenceResult.PASS,
                    signature=FAILURE if failed else None,
                )
                facts = facts.model_copy(update={"verification": verification})
        if self.drop:
            facts = facts.model_copy(
                update={"checks": tuple(check for check in facts.checks if check is not self.drop)}
            )
        if self.bad_binding:
            facts = facts.model_copy(update={"context_digest": OTHER})
        return facts


@dataclass
class Harness:
    sessions: async_sessionmaker[AsyncSession]
    tenant: UUID
    goal: UUID
    asset: UUID
    owner: UUID
    spec: object
    actor: Principal
    gate: FixtureGate

    async def run(self, operation, **kwargs):
        async with self.sessions() as session:
            async with session.begin():
                return await operation(session, **kwargs)

    async def create(self, command=None, **changes):
        return await self.run(
            create_mission,
            **(
                dict(
                    actor=self.actor,
                    command=command or CreateMissionCommand(operation_id=uuid4(), spec=self.spec),
                    resolver=self.gate,
                )
                | changes
            ),
        )

    async def transition(self, view, target, command=None, **changes):
        return await self.run(
            transition_mission,
            **(
                dict(
                    actor=self.actor,
                    mission_id=view.spec.id,
                    command=command
                    or TransitionCommand(
                        operation_id=uuid4(), expected_row_version=view.row_version, target=target
                    ),
                    resolver=self.gate,
                )
                | changes
            ),
        )

    async def checkpoint(self, view, checkpoint, command=None, **changes):
        return await self.run(
            record_mission_checkpoint,
            **(
                dict(
                    actor=self.actor,
                    mission_id=view.spec.id,
                    command=command
                    or CheckpointCommand(
                        operation_id=uuid4(),
                        expected_row_version=view.row_version,
                        checkpoint=checkpoint,
                    ),
                    resolver=self.gate,
                )
                | changes
            ),
        )

    async def current(self, mission_id=None):
        return await self.run(
            get_mission, tenant_id=self.tenant, mission_id=mission_id or self.spec.id
        )

    async def events(self, **kwargs):
        return await self.run(
            list_mission_events, tenant_id=self.tenant, mission_id=self.spec.id, **kwargs
        )

    async def executing(self):
        view = (await self.create()).mission
        for state in (S.ELIGIBILITY_CHECK, S.APPROVED, S.RESERVING, S.PLANNING, S.EXECUTING):
            view = (await self.transition(view, state)).mission
        return view

    async def assert_audit(self):
        events = await self.events(limit=1000)
        assert [event.sequence for event in events] == list(range(1, len(events) + 1))
        async with self.sessions() as session:
            outbox = tuple(
                await session.scalars(
                    select(OutboxEvent)
                    .where(
                        OutboxEvent.tenant_id == self.tenant,
                        OutboxEvent.aggregate_type == "mission",
                    )
                    .order_by(OutboxEvent.aggregate_version)
                )
            )
            audits = tuple(
                await session.scalars(
                    select(AuditEvent).where(
                        AuditEvent.tenant_id == self.tenant, AuditEvent.resource_type == "mission"
                    )
                )
            )
        assert [event.id for event in events] == [row.id for row in outbox]
        assert {row.id for row in audits} == {event.id for event in events}
        assert [row.aggregate_version for row in outbox] == [event.sequence for event in events]
        for index, (event, row) in enumerate(zip(events, outbox, strict=True)):
            previous_id = events[index - 1].id if index else None
            assert event.previous_event_id == row.causation_id == previous_id
            assert event.payload_digest == row.payload_digest == digest_tool_arguments(row.payload)
            assert event.policy_decision_id == row.policy_decision_id
            assert "objective" not in row.payload and "warrant" not in row.payload
        return events


@pytest.fixture
async def ledger():
    engine = create_async_engine(DATABASE_URL, hide_parameters=True)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    tenant, owner, goal, asset = (uuid4() for _ in range(4))
    spec = sample_spec(tenant=tenant, goal=goal, asset=asset, human=owner)
    try:
        async with sessions() as session:
            async with session.begin():
                session.add(
                    Organization(id=tenant, slug=f"mission-{tenant.hex}", name="Mission fixture")
                )
                session.add(
                    User(
                        id=owner,
                        email=f"{owner.hex}@example.invalid",
                        display_name="Mission fixture",
                    )
                )
                await session.flush()
                await session.execute(
                    text(
                        "INSERT INTO identity.memberships (id, tenant_id, user_id, role) VALUES (:id,:tenant,:user,'owner')"
                    ),
                    {"id": uuid4(), "tenant": tenant, "user": owner},
                )
                session.add(
                    Goal(
                        id=goal,
                        tenant_id=tenant,
                        owner_id=owner,
                        status="active",
                        current_version=1,
                    )
                )
                session.add(
                    Asset(
                        id=asset,
                        tenant_id=tenant,
                        asset_type="repository",
                        name="Fixture",
                        canonical_ref=f"fixture/{asset.hex}",
                        status="active",
                    )
                )
                await session.flush()
                charter = GoalSpec(
                    objective="Observe isolated CI",
                    asset_scope=(str(asset),),
                    horizon=date(2027, 12, 31),
                    measures=(
                        {
                            "id": "ci_rate",
                            "sli": "CI success",
                            "target": 0.9,
                            "window": "7d",
                            "source": "fixture",
                            "min_sample_size": 1,
                        },
                    ),
                    guardrails=(
                        {
                            "kind": "metric_threshold",
                            "id": "ci_floor",
                            "metric_id": "ci_rate",
                            "comparison": "gte",
                            "threshold": 0.5,
                        },
                    ),
                    autonomy_profile="branch_only",
                    spending={"usd_per_month": 5.0, "usd_per_mission": 1.0},
                    stop_conditions=("Stop when blocked",),
                )
                session.add(
                    GoalVersion(
                        tenant_id=tenant,
                        goal_id=goal,
                        version=1,
                        spec=charter.model_dump(mode="json"),
                        created_by=owner,
                    )
                )
        yield Harness(sessions, tenant, goal, asset, owner, spec, sample_actor(spec), FixtureGate())
    finally:
        try:
            async with sessions() as session:
                async with session.begin():
                    for model in (
                        OutboxEvent,
                        AuditEvent,
                        MissionEvent,
                        MissionCheckpoint,
                        MissionVersion,
                        Mission,
                    ):
                        await session.execute(
                            model.__table__.delete().where(model.tenant_id == tenant)
                        )
                    await session.execute(
                        GoalVersion.__table__.delete().where(GoalVersion.tenant_id == tenant)
                    )
                    await session.execute(Goal.__table__.delete().where(Goal.tenant_id == tenant))
                    await session.execute(Asset.__table__.delete().where(Asset.tenant_id == tenant))
                    await session.execute(
                        text("DELETE FROM identity.memberships WHERE tenant_id=:tenant"),
                        {"tenant": tenant},
                    )
                    await session.execute(User.__table__.delete().where(User.id == owner))
                    await session.execute(
                        Organization.__table__.delete().where(Organization.id == tenant)
                    )
        finally:
            await engine.dispose()


async def test_proposal_revision_replay_and_transactional_history(ledger):
    command = CreateMissionCommand(operation_id=uuid4(), spec=ledger.spec)
    created = await ledger.create(command)
    assert created.mission.state is S.PROPOSED and created.mission.warrant is None
    replay = await ledger.create(command)
    assert replay.replayed and replay.event_id == created.event_id
    spec2 = ledger.spec.model_copy(
        update={"objective": "Repair a more specific isolated regression"}
    )
    revised_command = ReviseMissionCommand(operation_id=uuid4(), expected_row_version=1, spec=spec2)
    revised = await ledger.run(
        revise_proposed_mission, actor=ledger.actor, command=revised_command, resolver=ledger.gate
    )
    assert revised.mission.current_plan_version == revised.mission.row_version == 2
    old = await ledger.run(
        get_mission_version, tenant_id=ledger.tenant, mission_id=ledger.spec.id, version=1
    )
    assert old.spec == ledger.spec
    new = await ledger.run(
        get_mission_version, tenant_id=ledger.tenant, mission_id=ledger.spec.id, version=2
    )
    assert new.spec == spec2
    exact_replay = await ledger.run(
        revise_proposed_mission, actor=ledger.actor, command=revised_command, resolver=ledger.gate
    )
    assert exact_replay.replayed and exact_replay.event_id == revised.event_id
    with pytest.raises(MissionError) as exc:
        await ledger.run(
            revise_proposed_mission,
            actor=ledger.actor,
            command=revised_command.model_copy(update={"spec": ledger.spec}),
            resolver=ledger.gate,
        )
    assert exc.value.code is MissionErrorCode.CONFLICT
    entered = await ledger.transition(revised.mission, S.ELIGIBILITY_CHECK)
    assert entered.mission.row_version == 3
    events = await ledger.assert_audit()
    assert [item.event_type for item in events] == [
        "mission.created",
        "mission.revised",
        "mission.state.eligibility_check",
    ]
    assert [item.sequence for item in await ledger.events(after_sequence=1, limit=1)] == [2]


async def test_gate_absence_and_denial_rollback_even_if_caller_catches(ledger):
    with pytest.raises(MissionError) as exc:
        await ledger.create(resolver=None)
    assert exc.value.code is MissionErrorCode.GATE_UNAVAILABLE
    assert await ledger.current() is None
    view = (await ledger.create()).mission
    ledger.gate.drop = G.ELIGIBILITY_INPUTS
    marker_id = uuid4()
    ledger.gate.marker_id = marker_id
    # The gate writes a fixture marker then returns incomplete facts. Nested
    # transaction must roll it back even when outer caller catches the denial.
    async with ledger.sessions() as session:
        async with session.begin():
            with pytest.raises(MissionError) as exc:
                await transition_mission(
                    session,
                    actor=ledger.actor,
                    mission_id=ledger.spec.id,
                    command=TransitionCommand(
                        operation_id=uuid4(),
                        expected_row_version=view.row_version,
                        target=S.ELIGIBILITY_CHECK,
                    ),
                    resolver=ledger.gate,
                )
            assert exc.value.code is MissionErrorCode.GATE_DENIED
    async with ledger.sessions() as session:
        assert await session.get(AuditEvent, marker_id) is None
    assert (await ledger.current()).row_version == 1
    assert len(await ledger.assert_audit()) == 1


async def test_competing_expected_revision_has_one_winner(ledger):
    view = (await ledger.create()).mission

    async def compete():
        try:
            return await ledger.transition(view, S.ELIGIBILITY_CHECK)
        except MissionError as exc:
            return exc.code

    results = await asyncio.wait_for(asyncio.gather(compete(), compete()), timeout=15)
    assert sum(item == MissionErrorCode.STALE_VERSION for item in results) == 1
    assert (await ledger.current()).row_version == 2
    assert len(await ledger.assert_audit()) == 2


async def test_concurrent_same_operation_is_single_event_and_replay(ledger):
    view = (await ledger.create()).mission
    command = TransitionCommand(
        operation_id=uuid4(), expected_row_version=view.row_version, target=S.ELIGIBILITY_CHECK
    )
    first, second = await asyncio.wait_for(
        asyncio.gather(
            ledger.transition(view, S.ELIGIBILITY_CHECK, command),
            ledger.transition(view, S.ELIGIBILITY_CHECK, command),
        ),
        timeout=15,
    )
    assert first.event_id == second.event_id
    assert {first.replayed, second.replayed} == {True, False}
    assert len(await ledger.assert_audit()) == 2


async def test_durable_checkpoint_unknown_effect_fences_delivery_and_outcome(ledger):
    view = await ledger.executing()
    assert view.warrant is not None
    effect = ExternalEffect(
        operation_id=uuid4(), correlation_digest=OTHER, state=ExternalState.UNKNOWN
    )
    cp = sample_checkpoint(view, effects=(effect,))
    command = CheckpointCommand(
        operation_id=uuid4(), expected_row_version=view.row_version, checkpoint=cp
    )
    saved = await ledger.checkpoint(view, cp, command)
    replay = await ledger.checkpoint(view, cp, command)
    assert replay.replayed and replay.event_id == saved.event_id
    assert (await ledger.current()).checkpoint.checkpoint.has_unknown_effects
    with pytest.raises(MissionError) as exc:
        await ledger.transition(saved.mission, S.VERIFYING)
    assert exc.value.code is MissionErrorCode.RECONCILIATION_REQUIRED
    reconciled = effect.model_copy(
        update={"state": ExternalState.RECONCILED, "outcome_digest": EVIDENCE}
    )
    cp2 = cp.model_copy(update={"external_effects": (reconciled,)})
    view = (await ledger.checkpoint(saved.mission, cp2)).mission
    histories = await ledger.run(
        list_mission_checkpoints, tenant_id=ledger.tenant, mission_id=ledger.spec.id
    )
    assert len(histories) == 2 and histories[0].checkpoint == cp and histories[1].checkpoint == cp2
    view = (await ledger.transition(view, S.VERIFYING)).mission
    ledger.gate.drop = G.VERIFICATION_COMPLETE
    with pytest.raises(MissionError):
        await ledger.transition(view, S.READY_TO_DELIVER)
    ledger.gate.drop = None
    view = (await ledger.transition(view, S.READY_TO_DELIVER)).mission
    assert not view.execution_succeeded
    for state in (S.WAITING_APPROVAL, S.DELIVERING, S.PENDING_OUTCOME):
        view = (await ledger.transition(view, state)).mission
    assert view.execution_succeeded and not view.outcome_verified
    assert (await ledger.current()).delivered_artifact_digest == ARTIFACT
    view = (await ledger.transition(view, S.OUTCOME_VERIFIED)).mission
    assert view.execution_succeeded and view.outcome_verified
    events = await ledger.assert_audit()
    assert any(
        event.verification_id is not None and event.verification_digest == EVIDENCE
        for event in events
    )
    assert any(event.checkpoint_id == histories[0].id for event in events)


async def test_repair_signature_and_bounds_persist_across_transactions(ledger):
    view = await ledger.executing()
    view = (await ledger.checkpoint(view, sample_checkpoint(view))).mission
    view = (await ledger.transition(view, S.VERIFYING)).mission
    view = (await ledger.transition(view, S.REPAIRING)).mission
    assert (await ledger.current()).repair_failures == (FAILURE,)
    view = (await ledger.transition(view, S.EXECUTING)).mission
    with pytest.raises(MissionError) as exc:
        await ledger.transition(view, S.VERIFYING)
    assert exc.value.code is MissionErrorCode.EVIDENCE_INVALID
    view = (await ledger.checkpoint(view, sample_checkpoint(view, artifact=OTHER, steps=2))).mission
    view = (await ledger.transition(view, S.VERIFYING)).mission
    with pytest.raises(MissionError) as exc:
        await ledger.transition(view, S.REPAIRING)
    assert exc.value.code is MissionErrorCode.NO_PROGRESS
    view = (await ledger.transition(view, S.FAILED)).mission
    assert view.repair_cycles == 1 and view.state is S.FAILED
    assert not view.execution_succeeded
    await ledger.assert_audit()


async def test_stale_goal_prevents_progress_but_safe_cancel_remains_available(ledger):
    view = (await ledger.create()).mission
    for state in (S.ELIGIBILITY_CHECK, S.APPROVED, S.RESERVING, S.PLANNING):
        view = (await ledger.transition(view, state)).mission
    async with ledger.sessions() as session:
        async with session.begin():
            await session.execute(
                update(Goal).where(Goal.id == ledger.goal).values(status="suspended")
            )
    with pytest.raises(MissionError) as exc:
        await ledger.transition(view, S.EXECUTING)
    assert exc.value.code is MissionErrorCode.GOAL_CHANGED
    for state in (S.CANCEL_REQUESTED, S.COMPENSATING, S.CANCELLED):
        view = (await ledger.transition(view, state)).mission
    assert view.state is S.CANCELLED
    await ledger.assert_audit()


async def test_wrong_tenant_cannot_read_or_mutate_mission(ledger):
    view = (await ledger.create()).mission
    other = uuid4()
    async with ledger.sessions() as session:
        async with session.begin():
            session.add(Organization(id=other, slug=f"mission-{other.hex}", name="Other tenant"))
    try:
        assert await ledger.run(get_mission, tenant_id=other, mission_id=view.spec.id) is None
        assert await ledger.run(list_mission_events, tenant_id=other, mission_id=view.spec.id) == ()
        actor = Principal(id=uuid4(), type=PrincipalType.HUMAN_USER, tenant_id=other)
        with pytest.raises(MissionError) as exc:
            await ledger.transition(view, S.ELIGIBILITY_CHECK, actor=actor)
        assert exc.value.code is MissionErrorCode.NOT_FOUND
        await ledger.assert_audit()
    finally:
        async with ledger.sessions() as session:
            async with session.begin():
                await session.execute(
                    Organization.__table__.delete().where(Organization.id == other)
                )


async def test_outer_transaction_rollback_removes_aggregate_history_and_outbox(ledger):
    command = CreateMissionCommand(operation_id=uuid4(), spec=ledger.spec)
    async with ledger.sessions() as session:
        tx = await session.begin()
        created = await create_mission(
            session, actor=ledger.actor, command=command, resolver=ledger.gate
        )
        await tx.rollback()
    assert await ledger.current() is None
    async with ledger.sessions() as session:
        assert await session.get(MissionEvent, created.event_id) is None
        assert await session.get(OutboxEvent, created.event_id) is None
        assert await session.get(AuditEvent, created.event_id) is None
    retry = await ledger.create(command)
    assert not retry.replayed
    await ledger.assert_audit()


async def test_postgres_immutability_and_goal_version_fk(ledger):
    view = (await ledger.create()).mission
    with pytest.raises(DBAPIError):
        async with ledger.sessions() as session:
            async with session.begin():
                await session.execute(
                    update(MissionVersion)
                    .where(MissionVersion.mission_id == view.spec.id)
                    .values(spec_digest=OTHER)
                )
    with pytest.raises(IntegrityError):
        async with ledger.sessions() as session:
            async with session.begin():
                await session.execute(
                    update(Mission).where(Mission.id == view.spec.id).values(goal_version=99)
                )
    assert (await ledger.current()).spec == ledger.spec
    await ledger.assert_audit()
