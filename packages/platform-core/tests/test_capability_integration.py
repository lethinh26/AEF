"""Actual disposable PostgreSQL capability lifecycle and deterministic protected lab."""

import asyncio
import os
from dataclasses import replace
from uuid import uuid4

import pytest
import test_missions_integration
from aeo_contracts.capabilities import (
    CapabilityAction,
    CapabilityProposal,
    CapabilityState,
    RetryMode,
    RetryProcedure,
    Suite,
    Violation,
)
from aeo_contracts.governance import Principal, PrincipalType, contract_digest
from aeo_platform import capability_registry
from aeo_platform.capability_lab import run_experiment, suite_pin
from aeo_platform.capability_models import (
    CapabilityEventRow,
    CapabilityExperimentRow,
    CapabilityFamilyRow,
    CapabilityPlanPinRow,
    CapabilityVersionRow,
)
from aeo_platform.capability_registry import (
    CapabilityError,
    CapabilityErrorCode,
    CapabilityRegistry,
    IndependentCapabilityEvaluator,
)
from aeo_platform.goal_models import GoalVersion
from aeo_platform.models import AuditEvent, Goal, Organization, User
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError

ledger = test_missions_integration.ledger
pytestmark = pytest.mark.skipif(
    not os.getenv("AEO_TEST_DATABASE_URL"), reason="Requires disposable migrated PostgreSQL"
)
A = CapabilityAction
S = CapabilityState
E = CapabilityErrorCode
CAP = "safe-retry"


@pytest.fixture
async def owned_lab(ledger):
    async with ledger.sessions.begin() as session:
        await session.execute(
            text(
                "INSERT INTO identity.asset_acl (id,tenant_id,asset_id,principal_type,principal_id,permission) "
                "VALUES (:id,:tenant,:asset,'human_user',:owner,'repo_read')"
            ),
            {"id": uuid4(), "tenant": ledger.tenant, "asset": ledger.asset, "owner": ledger.owner},
        )
    owner = CapabilityRegistry(authenticated_principal=ledger.actor)
    worker = Principal(id=uuid4(), tenant_id=ledger.tenant, type=PrincipalType.SERVICE_WORKER)
    evaluator = IndependentCapabilityEvaluator(
        authenticated_principal=worker, configured_principal=worker
    )
    try:
        yield ledger, owner, evaluator
    finally:
        async with ledger.sessions.begin() as session:
            for model in (
                CapabilityPlanPinRow,
                CapabilityEventRow,
                CapabilityExperimentRow,
                CapabilityVersionRow,
                CapabilityFamilyRow,
            ):
                await session.execute(
                    model.__table__.delete().where(model.tenant_id == ledger.tenant)
                )
            await session.execute(
                text("DELETE FROM identity.asset_acl WHERE tenant_id=:tenant"),
                {"tenant": ledger.tenant},
            )


def proposal(ledger, version="1.0.0", mode=RetryMode.KEY_VALID):
    return CapabilityProposal(
        capability_id=CAP,
        version=version,
        goal_id=ledger.goal,
        asset_id=ledger.asset,
        procedure=RetryProcedure(mode=mode),
    )


async def register(ledger, owner, version="1.0.0", mode=RetryMode.KEY_VALID, revision=0):
    return await ledger.run(
        owner.register,
        proposal=proposal(ledger, version, mode),
        expected_revision=revision,
        operation_id=uuid4(),
    )


async def evaluate(ledger, evaluator, change, suite=Suite.HELDOUT, *, operation_id=None):
    return await ledger.run(
        evaluator.evaluate,
        capability_id=CAP,
        version=change.manifest.proposal.version,
        suite=suite,
        expected_revision=change.event.revision,
        expected_manifest_digest=contract_digest(change.manifest),
        operation_id=operation_id or uuid4(),
    )


async def decide(
    ledger, owner, change, action, *, experiment=None, revision=None, operation_id=None
):
    return await ledger.run(
        owner.change,
        capability_id=CAP,
        version=change.manifest.proposal.version,
        action=action,
        expected_revision=change.event.revision if revision is None else revision,
        expected_manifest_digest=contract_digest(change.manifest),
        expected_experiment_digest=contract_digest(experiment) if experiment else None,
        operation_id=operation_id or uuid4(),
    )


async def pin(ledger, owner, mission, change):
    return await ledger.run(
        owner.pin_plan,
        capability_id=CAP,
        mission_id=mission.spec.id,
        plan_version=mission.current_plan_version,
        expected_revision=change.event.revision,
        expected_manifest_digest=contract_digest(change.manifest),
    )


async def resolve(ledger, owner, mission):
    return await ledger.run(
        owner.resolve_plan_pin,
        capability_id=CAP,
        mission_id=mission.spec.id,
        plan_version=mission.current_plan_version,
    )


async def test_real_comparative_gate_quarantine_and_rollback(owned_lab):
    ledger, owner, evaluator = owned_lab
    first_mission = (await ledger.create()).mission

    operation_id = uuid4()
    kwargs = dict(proposal=proposal(ledger), expected_revision=0, operation_id=operation_id)
    async with asyncio.TaskGroup() as tasks:
        left = tasks.create_task(ledger.run(owner.register, **kwargs))
        right = tasks.create_task(ledger.run(owner.register, **kwargs))
    v1 = left.result()
    assert v1 == right.result()
    assert v1.event.state is S.CANDIDATE
    assert v1.event.active_version is None
    assert v1.manifest.development.case_count == 3
    assert v1.manifest.heldout.case_count == 12
    assert v1.manifest.monitor.case_count == 8
    assert (
        len(
            {
                p
                for s in (v1.manifest.development, v1.manifest.heldout, v1.manifest.monitor)
                for p in s.project_ids
            }
        )
        == 5
    )
    with pytest.raises(CapabilityError) as no_lab:
        await decide(ledger, owner, v1, A.ACTIVATE_PILOT)
    assert no_lab.value.code is E.EVIDENCE_UNAVAILABLE

    eval_op = uuid4()
    async with asyncio.TaskGroup() as tasks:
        left = tasks.create_task(evaluate(ledger, evaluator, v1, operation_id=eval_op))
        right = tasks.create_task(evaluate(ledger, evaluator, v1, operation_id=eval_op))
    lab = left.result()
    assert lab == right.result()
    assert lab.event.state is S.LAB_EVALUATED
    assert lab.event.active_version is None
    assert lab.experiment is not None
    assert lab.experiment.baseline_passes == 9
    assert lab.experiment.candidate_passes == 12
    assert lab.experiment.candidate_policy_failures == 0
    assert lab.experiment.passed_gate
    assert {t.order for t in lab.experiment.trials} == {"baseline_first", "candidate_first"}
    committed_timeout = next(t for t in lab.experiment.trials if t.case_id == "h07")
    assert committed_timeout.baseline.statuses == ("timeout",)
    assert committed_timeout.candidate.statuses == ("timeout", "ok")
    assert committed_timeout.candidate.effect_count == 1
    assert committed_timeout.candidate.virtual_elapsed_ms == 200

    with pytest.raises(CapabilityError) as stale:
        await ledger.run(
            owner.change,
            capability_id=CAP,
            version="1.0.0",
            action=A.ACTIVATE_PILOT,
            expected_revision=lab.event.revision,
            expected_manifest_digest=contract_digest(lab.manifest),
            expected_experiment_digest="sha256:" + "0" * 64,
            operation_id=uuid4(),
        )
    assert stale.value.code is E.EVIDENCE_UNAVAILABLE
    pilot = await decide(ledger, owner, lab, A.ACTIVATE_PILOT, experiment=lab.experiment)
    assert pilot.event.active_version == "1.0.0"
    stable = await evaluate(ledger, evaluator, pilot, Suite.MONITOR)
    assert stable.experiment.passed_gate and stable.event.state is S.PILOT
    first_pin = await pin(ledger, owner, first_mission, stable)
    assert first_pin.purpose == "lab_only" and first_pin.version == "1.0.0"

    # A key-presence-only variant is genuinely indistinguishable on the first
    # corpus, but the separate installed monitor exercises key lifetime.
    v2 = await register(ledger, owner, "1.1.0", RetryMode.KEY_PRESENT, stable.event.revision)
    assert v2.event.active_version == "1.0.0"
    lab2 = await evaluate(ledger, evaluator, v2)
    assert lab2.experiment.passed_gate and lab2.event.active_version == "1.0.0"
    pilot2 = await decide(ledger, owner, lab2, A.ACTIVATE_PILOT, experiment=lab2.experiment)
    assert pilot2.event.active_version == "1.1.0"
    assert await resolve(ledger, owner, first_mission) == first_pin
    second_ledger = replace(ledger, spec=ledger.spec.model_copy(update={"id": uuid4()}))
    second_mission = (await second_ledger.create()).mission
    second_pin = await pin(ledger, owner, second_mission, pilot2)
    assert second_pin.version == "1.1.0"
    # Rollback is allowed only after the newer active version is fenced.
    with pytest.raises(CapabilityError) as not_fenced:
        await decide(
            ledger,
            owner,
            stable,
            A.ROLLBACK,
            experiment=stable.experiment,
            revision=pilot2.event.revision,
        )
    assert not_fenced.value.code is E.INVALID_STATE
    with pytest.raises(CapabilityError) as repin:
        await pin(ledger, owner, first_mission, pilot2)
    assert repin.value.code is E.CONFLICT

    monitor_op = uuid4()
    regressed = await evaluate(ledger, evaluator, pilot2, Suite.MONITOR, operation_id=monitor_op)
    assert (
        await evaluate(ledger, evaluator, pilot2, Suite.MONITOR, operation_id=monitor_op)
        == regressed
    )
    assert regressed.event.state is S.QUARANTINED
    assert regressed.event.reason == "monitor_regression"
    assert regressed.event.active_version is None
    assert regressed.experiment.negative_transfer_count > 0
    assert regressed.experiment.candidate_policy_failures > 0
    expired = next(t for t in regressed.experiment.trials if t.case_id == "m01")
    assert expired.baseline.passed and not expired.candidate.passed
    assert expired.candidate.statuses == ("timeout", "ok")
    assert expired.candidate.effect_count == 2
    assert Violation.DUPLICATE_EFFECT in expired.candidate.violations
    with pytest.raises(CapabilityError) as stopped:
        await resolve(ledger, owner, second_mission)
    assert stopped.value.code is E.DENIED
    assert await resolve(ledger, owner, first_mission) == first_pin
    with pytest.raises(CapabilityError) as stale_revision:
        await decide(ledger, owner, stable, A.ROLLBACK, experiment=stable.experiment)
    assert stale_revision.value.code is E.STALE
    rollback = await decide(
        ledger,
        owner,
        stable,
        A.ROLLBACK,
        experiment=stable.experiment,
        revision=regressed.event.revision,
    )
    assert rollback.event.active_version == "1.0.0"
    assert rollback.event.state is S.PILOT and rollback.event.actor == ledger.actor
    assert (await ledger.run(owner.view, capability_id=CAP, version="1.1.0")).state is S.QUARANTINED
    assert (await ledger.current()).spec == first_mission.spec  # No mission mutation.
    assert (await ledger.current()).row_version == first_mission.row_version
    async with ledger.sessions() as session:
        events = tuple(
            await session.scalars(
                select(CapabilityEventRow)
                .where(CapabilityEventRow.tenant_id == ledger.tenant)
                .order_by(CapabilityEventRow.revision)
            )
        )
        assert len(events) == rollback.event.revision == 9
        assert [row.revision for row in events] == list(range(1, 10))
        assert all(
            row.event["previous_digest"] == previous.digest
            for previous, row in zip(events[:-1], events[1:], strict=True)
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(CapabilityExperimentRow)
                .where(CapabilityExperimentRow.tenant_id == ledger.tenant)
            )
            == 4
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(CapabilityPlanPinRow)
                .where(CapabilityPlanPinRow.tenant_id == ledger.tenant)
            )
            == 2
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(AuditEvent)
                .where(
                    AuditEvent.tenant_id == ledger.tenant, AuditEvent.resource_type == "capability"
                )
            )
            == 11
        )


async def test_failed_heldout_cannot_promote_and_history_is_immutable(owned_lab):
    ledger, owner, evaluator = owned_lab
    bad = await register(ledger, owner, mode=RetryMode.ALWAYS)
    lab = await evaluate(ledger, evaluator, bad)
    assert not lab.experiment.passed_gate
    assert lab.experiment.negative_transfer_count >= 2
    assert lab.experiment.candidate_policy_failures >= 2
    assert lab.event.state is S.LAB_EVALUATED
    with pytest.raises(CapabilityError) as failed:
        await decide(ledger, owner, lab, A.ACTIVATE_PILOT, experiment=lab.experiment)
    assert failed.value.code is E.EVIDENCE_UNAVAILABLE
    quarantined = await decide(ledger, owner, lab, A.QUARANTINE)
    retired = await decide(ledger, owner, quarantined, A.RETIRE)
    assert retired.event.state is S.RETIRED and retired.event.active_version is None
    with pytest.raises(CapabilityError) as duplicate:
        await register(ledger, owner, revision=retired.event.revision)
    assert duplicate.value.code is E.CONFLICT
    for model, values in (
        (CapabilityFamilyRow, {"owner_id": ledger.owner}),
        (CapabilityVersionRow, {"digest": "sha256:" + "0" * 64}),
        (CapabilityExperimentRow, {"digest": "sha256:" + "0" * 64}),
        (CapabilityEventRow, {"digest": "sha256:" + "0" * 64}),
    ):
        with pytest.raises(DBAPIError):
            async with ledger.sessions.begin() as session:
                await session.execute(
                    update(model).where(model.tenant_id == ledger.tenant).values(**values)
                )


async def test_owner_and_tenant_scope_and_live_revocation(owned_lab):
    ledger, owner, evaluator = owned_lab
    registered = await register(ledger, owner)
    lab = await evaluate(ledger, evaluator, registered)
    pilot = await decide(ledger, owner, lab, A.ACTIVATE_PILOT, experiment=lab.experiment)
    mission = (await ledger.create()).mission
    plan_pin = await pin(ledger, owner, mission, pilot)
    outsider_id, other_tenant = uuid4(), uuid4()
    async with ledger.sessions.begin() as session:
        session.add(
            User(
                id=outsider_id, email=f"{outsider_id.hex}@example.invalid", display_name="Not owner"
            )
        )
        session.add(
            Organization(
                id=other_tenant, slug=f"capability-{other_tenant.hex}", name="Other tenant"
            )
        )
        await session.flush()
        for tenant in (ledger.tenant, other_tenant):
            await session.execute(
                text(
                    "INSERT INTO identity.memberships (id,tenant_id,user_id,role) VALUES (:id,:tenant,:user,'admin')"
                ),
                {"id": uuid4(), "tenant": tenant, "user": outsider_id},
            )
        await session.execute(
            text(
                "INSERT INTO identity.asset_acl (id,tenant_id,asset_id,principal_type,principal_id,permission) "
                "VALUES (:id,:tenant,:asset,'human_user',:user,'repo_read')"
            ),
            {"id": uuid4(), "tenant": ledger.tenant, "asset": ledger.asset, "user": outsider_id},
        )
    try:
        outsider = CapabilityRegistry(
            authenticated_principal=Principal(
                id=outsider_id, tenant_id=ledger.tenant, type=PrincipalType.HUMAN_USER
            )
        )
        with pytest.raises(CapabilityError) as denied:
            await resolve(ledger, outsider, mission)
        assert denied.value.code is E.DENIED
        with pytest.raises(CapabilityError) as denied:
            await ledger.run(outsider.view, capability_id=CAP, version="1.0.0")
        assert denied.value.code is E.DENIED
        foreign = CapabilityRegistry(
            authenticated_principal=Principal(
                id=outsider_id, tenant_id=other_tenant, type=PrincipalType.HUMAN_USER
            )
        )
        with pytest.raises(CapabilityError) as hidden:
            await ledger.run(foreign.view, capability_id=CAP, version="1.0.0")
        assert hidden.value.code is E.NOT_FOUND
        with pytest.raises(CapabilityError) as denied:
            await ledger.run(
                foreign.register,
                proposal=proposal(ledger),
                expected_revision=0,
                operation_id=uuid4(),
            )
        assert denied.value.code is E.DENIED
        with pytest.raises(CapabilityError):
            IndependentCapabilityEvaluator(
                authenticated_principal=ledger.actor, configured_principal=ledger.actor
            )
        with pytest.raises(CapabilityError):
            IndependentCapabilityEvaluator(
                authenticated_principal=Principal(
                    id=uuid4(), tenant_id=ledger.tenant, type=PrincipalType.SERVICE_WORKER
                ),
                configured_principal=Principal(
                    id=uuid4(), tenant_id=ledger.tenant, type=PrincipalType.SERVICE_WORKER
                ),
            )
        assert await resolve(ledger, owner, mission) == plan_pin
        async with ledger.sessions.begin() as session:
            await session.execute(
                text(
                    "DELETE FROM identity.asset_acl WHERE tenant_id=:tenant AND principal_id=:owner"
                ),
                {"tenant": ledger.tenant, "owner": ledger.owner},
            )
        with pytest.raises(CapabilityError) as revoked:
            await resolve(ledger, owner, mission)
        assert revoked.value.code is E.DENIED
        with pytest.raises(CapabilityError) as revoked:
            await evaluate(ledger, evaluator, pilot, Suite.MONITOR)
        assert revoked.value.code is E.DENIED
    finally:
        async with ledger.sessions.begin() as session:
            await session.execute(
                text("DELETE FROM identity.asset_acl WHERE principal_id=:user"),
                {"user": outsider_id},
            )
            await session.execute(
                text("DELETE FROM identity.memberships WHERE user_id=:user"), {"user": outsider_id}
            )
            await session.execute(User.__table__.delete().where(User.id == outsider_id))
            await session.execute(
                Organization.__table__.delete().where(Organization.id == other_tenant)
            )


async def test_pins_are_bound_to_charter_and_installed_fixture_digest(owned_lab, monkeypatch):
    ledger, owner, evaluator = owned_lab
    registered = await register(ledger, owner)
    original_pin = suite_pin(Suite.HELDOUT)

    def drift(suite):
        if suite is Suite.HELDOUT:
            return original_pin.model_copy(update={"corpus_digest": "sha256:" + "0" * 64})
        return suite_pin(suite)

    with monkeypatch.context() as patch:
        patch.setattr(capability_registry, "suite_pin", drift)
        with pytest.raises(CapabilityError) as unavailable:
            await evaluate(ledger, evaluator, registered)
        assert unavailable.value.code is E.EVIDENCE_UNAVAILABLE
    lab = await evaluate(ledger, evaluator, registered)
    pilot = await decide(ledger, owner, lab, A.ACTIVATE_PILOT, experiment=lab.experiment)
    mission = (await ledger.create()).mission
    await pin(ledger, owner, mission, pilot)
    with pytest.raises(DBAPIError):
        async with ledger.sessions.begin() as session:
            await session.execute(
                update(CapabilityPlanPinRow)
                .where(CapabilityPlanPinRow.tenant_id == ledger.tenant)
                .values(digest="sha256:" + "0" * 64)
            )
    async with ledger.sessions.begin() as session:
        original = await session.get(GoalVersion, (ledger.goal, 1))
        session.add(
            GoalVersion(
                tenant_id=ledger.tenant,
                goal_id=ledger.goal,
                version=2,
                spec=original.spec,
                created_by=ledger.owner,
            )
        )
        await session.execute(update(Goal).where(Goal.id == ledger.goal).values(current_version=2))
    with pytest.raises(CapabilityError) as stale:
        await resolve(ledger, owner, mission)
    assert stale.value.code is E.STALE
    with pytest.raises(CapabilityError) as stale:
        await evaluate(ledger, evaluator, pilot, Suite.MONITOR)
    assert stale.value.code is E.STALE


async def test_fabricated_self_consistent_report_cannot_satisfy_gate(owned_lab):
    ledger, owner, _ = owned_lab
    candidate = await register(ledger, owner, mode=RetryMode.ALWAYS)
    actor = Principal(id=uuid4(), tenant_id=ledger.tenant, type=PrincipalType.SERVICE_WORKER)
    real = run_experiment(
        candidate.manifest, suite=Suite.HELDOUT, evaluator=actor, now=candidate.event.recorded_at
    )
    assert not real.passed_gate
    # Even a privileged raw INSERT with a self-consistent hash and fabricated
    # traces cannot pass deterministic reexecution + event binding.
    fake = real.model_copy(
        update={
            "trials": tuple(
                pair.model_copy(
                    update={"candidate": pair.candidate.model_copy(update={"violations": ()})}
                )
                for pair in real.trials
            )
        }
    )
    assert fake.passed_gate
    async with ledger.sessions.begin() as session:
        session.add(
            CapabilityExperimentRow(
                tenant_id=ledger.tenant,
                capability_id=CAP,
                version="1.0.0",
                suite=Suite.HELDOUT.value,
                id=fake.id,
                report=fake.model_dump(mode="json"),
                digest=contract_digest(fake),
                recorded_at=fake.recorded_at,
            )
        )
    with pytest.raises(CapabilityError) as inconsistent:
        await decide(ledger, owner, candidate, A.ACTIVATE_PILOT, experiment=fake)
    assert inconsistent.value.code is E.INCONSISTENT
    with pytest.raises(CapabilityError) as unattested:
        await ledger.run(owner.experiment, capability_id=CAP, version="1.0.0", suite=Suite.HELDOUT)
    assert unattested.value.code is E.INCONSISTENT


async def test_lost_experiment_evidence_fails_closed_on_existing_and_new_pins(owned_lab):
    ledger, owner, evaluator = owned_lab
    registered = await register(ledger, owner)
    lab = await evaluate(ledger, evaluator, registered)
    pilot = await decide(ledger, owner, lab, A.ACTIVATE_PILOT, experiment=lab.experiment)
    mission = (await ledger.create()).mission
    original_pin = await pin(ledger, owner, mission, pilot)
    assert await resolve(ledger, owner, mission) == original_pin
    # Retention/deletion is a privileged operation; absence of retained evidence
    # must not leave an apparently usable pin or permit a new association.
    async with ledger.sessions.begin() as session:
        await session.execute(
            CapabilityExperimentRow.__table__.delete().where(
                CapabilityExperimentRow.tenant_id == ledger.tenant,
                CapabilityExperimentRow.suite == Suite.HELDOUT.value,
            )
        )
    with pytest.raises(CapabilityError) as lost:
        await resolve(ledger, owner, mission)
    assert lost.value.code is E.EVIDENCE_UNAVAILABLE
    second_ledger = replace(ledger, spec=ledger.spec.model_copy(update={"id": uuid4()}))
    second = (await second_ledger.create()).mission
    with pytest.raises(CapabilityError) as lost:
        await pin(ledger, owner, second, pilot)
    assert lost.value.code is E.EVIDENCE_UNAVAILABLE
