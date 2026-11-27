"""Opt-in real PostgreSQL runtime integration; all provider/tool I/O is synthetic."""

import json
import os
from dataclasses import replace
from uuid import uuid4

import pytest
from aeo_contracts.budgets import (
    AccountSpec,
    BudgetScope,
    BudgetUnits,
    ReservationStatus,
    utc_month_start,
)
from aeo_contracts.missions import MissionState
from aeo_contracts.runtime import RuntimeReason
from aeo_platform.authority_gateway import load_runtime_snapshot
from aeo_platform.authority_models import AuthorityPermit
from aeo_platform.budget_models import BudgetAccount, BudgetReservation
from aeo_platform.budgets import provision_budget_account
from aeo_platform.mission_models import Mission
from aeo_platform.missions import get_mission
from aeo_platform.models import AuditEvent
from aeo_platform.runtime_authority import (
    LiveRuntimePolicySource,
    PostgresRuntimeAuthority,
    ProtectedProviderRegistry,
)
from aeo_platform.runtime_ledger import PostgresRuntimeLedger
from aeo_platform.runtime_tool_authority import PostgresToolAuthorizationFactory
from runtime_test_fixtures import CONTEXT, KEY, configuration, harness, make_snapshot, response
from sqlalchemy import func, select, update
from test_authority_integration import authority  # noqa: F401
from test_missions_integration import ledger  # noqa: F401

pytestmark = pytest.mark.skipif(
    not os.getenv("AEO_TEST_DATABASE_URL"),
    reason="Set AEO_TEST_DATABASE_URL to an authorized disposable migrated PostgreSQL database",
)


class RuntimeDBFixture:
    def __init__(self, base, mission, binding, provider, runtime_authority, runtime_ledger):
        self.base, self.mission, self.binding, self.provider = base, mission, binding, provider
        self.authority, self.ledger = runtime_authority, runtime_ledger

    def harness(self, replies):
        return harness(
            replies,
            binding=self.binding,
            provider=self.provider,
            mission=self.mission,
            authority=self.authority,
            ledger=self.ledger,
        )

    async def reservations(self):
        async with self.base.sessions() as session:
            return tuple(
                await session.scalars(
                    select(BudgetReservation).where(BudgetReservation.tenant_id == self.base.tenant)
                )
            )

    async def audits(self):
        async with self.base.sessions() as session:
            return tuple(
                await session.scalars(
                    select(AuditEvent)
                    .where(
                        AuditEvent.tenant_id == self.base.tenant,
                        AuditEvent.correlation_id == self.binding.run_id,
                    )
                    .order_by(AuditEvent.created_at, AuditEvent.id)
                )
            )

    async def assert_spent(self, requests, cost, *, blocked=False):
        async with self.base.sessions() as session:
            rows = tuple(
                await session.scalars(
                    select(BudgetAccount).where(BudgetAccount.tenant_id == self.base.tenant)
                )
            )
        assert len(rows) == 3
        for row in rows:
            assert row.spent_requests == requests
            assert row.spent_cost_microusd == cost
            assert row.spent_steps == requests
            assert (
                row.reserved_cost_microusd
                == row.reserved_requests
                == row.reserved_steps
                == row.reserved_seconds
                == 0
            )
            assert row.blocked is blocked


@pytest.fixture
async def runtime_db(ledger):  # noqa: F811
    base = ledger
    mission = await base.executing()
    binding, provider, _ = configuration(mission)

    # Real mission state plus synthetic policy snapshot and protected grant.
    # A production composition supplies the durable governance loader instead.
    async def snapshot_loader(session, *, actor, mission_id):
        current = await get_mission(session, tenant_id=actor.tenant_id, mission_id=mission_id)
        if current is None:
            return None
        return current, make_snapshot(current)

    policy = LiveRuntimePolicySource(snapshot_loader, ProtectedProviderRegistry((provider,)))
    runtime_authority = PostgresRuntimeAuthority(base.sessions, policy)
    runtime_ledger = PostgresRuntimeLedger(base.sessions, runtime_authority)
    try:
        async with base.sessions() as session, session.begin():
            month = utc_month_start(await session.scalar(select(func.clock_timestamp())))
            for scope, scope_id, goal_id, period in (
                (BudgetScope.TENANT_MONTH, base.tenant, None, month),
                (BudgetScope.GOAL_MONTH, base.goal, base.goal, month),
                (BudgetScope.MISSION, mission.spec.id, base.goal, None),
            ):
                await provision_budget_account(
                    session,
                    AccountSpec(
                        tenant_id=base.tenant,
                        scope=scope,
                        scope_id=scope_id,
                        goal_id=goal_id,
                        goal_version=1 if goal_id is not None else None,
                        month_start=period,
                        limits=BudgetUnits(cost_microusd=4000, requests=4, steps=10, seconds=120),
                    ),
                )
        yield RuntimeDBFixture(base, mission, binding, provider, runtime_authority, runtime_ledger)
    finally:
        # Parent mission fixture owns all other tenant-local cleanup.
        async with base.sessions() as session, session.begin():
            for model in (BudgetReservation, BudgetAccount):
                await session.execute(
                    model.__table__.delete().where(model.tenant_id == base.tenant)
                )


async def test_real_committed_reservations_before_provider_and_tool_roundtrip(runtime_db):
    db = runtime_db
    h = db.harness([response(), response(candidate="Fixture candidate")])
    observed_claims = []

    async def verify_committed_start():
        reservations = await db.reservations()
        active = [row for row in reservations if row.status == ReservationStatus.STARTED]
        assert len(active) == 1 and active[0].claim_id is not None
        observed_claims.append(active[0].id)
        audit = await db.audits()
        assert any(
            row.action == "runtime.provider.started"
            and row.details["reservation_id"] == str(active[0].id)
            for row in audit
        )

    h.transport.callback = verify_committed_start
    outcome = await h.run()
    assert outcome.reason == RuntimeReason.CANDIDATE
    assert len(observed_claims) == 2 and len(set(observed_claims)) == 2
    assert len(h.tool.executions) == len(h.store.claims) == 1
    assert all(row.status == ReservationStatus.SETTLED for row in await db.reservations())
    await db.assert_spent(2, 2000)
    audit = await db.audits()
    assert sorted(row.action for row in audit) == sorted(
        [
            "runtime.provider.started",
            "runtime.provider.settled",
            "runtime.tool.proposed",
            "runtime.tool.claimed",
            "runtime.tool.completed",
            "runtime.provider.started",
            "runtime.provider.settled",
        ]
    )
    audit_json = json.dumps([row.details for row in audit])
    provider_events = [row for row in audit if row.action.startswith("runtime.provider.")]
    grant = db.provider.grant
    for event in provider_events:
        assert (
            event.details["input_price_microusd_per_million"]
            == grant.input_price_microusd_per_million
        )
        assert (
            event.details["output_price_microusd_per_million"]
            == grant.output_price_microusd_per_million
        )
        assert event.details["configured_model_digest"].startswith("sha256:")
    for event in provider_events:
        if event.action == "runtime.provider.settled":
            assert event.details["cost_measured"] is False
            assert (
                event.details["charge_method"]
                == "maximum_of_reservation_and_self_reported_usage_cost"
            )
            assert event.details["self_reported_usage_cost_microusd"] is not None
    assert CONTEXT not in audit_json and KEY not in audit_json
    assert "Fixture content" not in audit_json and "Fixture candidate" not in audit_json
    # Same trusted run ID cannot start a new provider request, even after restart.
    replay = db.harness([response(candidate="different")])
    result = await replay.run()
    assert result.reason in (RuntimeReason.DUPLICATE_CALL, RuntimeReason.BUDGET_DENIED)
    assert not replay.transport.calls
    await db.assert_spent(2, 2000)


async def test_real_budget_denial_prevents_network_after_cumulative_limit(runtime_db):
    db = runtime_db
    h = db.harness(
        [
            response(),
            response(call_id="call_second", arguments='{"path":"other.txt"}'),
            response(call_id="call_third", arguments='{"path":"third.txt"}'),
            response(candidate="Done"),
        ]
    )
    assert (await h.run()).reason == RuntimeReason.CANDIDATE
    await db.assert_spent(4, 4000)
    db.binding = db.binding.model_copy(update={"run_id": uuid4()})
    second = db.harness([response(candidate="Denied")])
    result = await second.run()
    assert result.reason == RuntimeReason.BUDGET_DENIED
    assert not second.transport.calls and not second.tool.executions


async def test_real_usage_overrun_blocks_all_budget_scopes(runtime_db):
    db = runtime_db
    h = db.harness(
        [
            response(
                usage={"prompt_tokens": 200000, "completion_tokens": 100, "total_tokens": 200100}
            )
        ]
    )
    result = await h.run()
    assert result.reason == RuntimeReason.BUDGET_OVERRUN and not h.tool.executions
    rows = await db.reservations()
    assert len(rows) == 1 and rows[0].status == ReservationStatus.OVERRUN
    await db.assert_spent(1, 2001, blocked=True)


async def test_real_mission_revoked_after_provider_response_denies_tool(runtime_db):
    db = runtime_db
    h = db.harness([response()])

    async def revoke():
        # Test-only direct mutation of fixture mission; production uses
        # authenticated lifecycle/control service and revokes permits.
        async with db.base.sessions() as session, session.begin():
            await session.execute(
                update(Mission)
                .where(
                    Mission.tenant_id == db.base.tenant,
                    Mission.id == db.mission.spec.id,
                )
                .values(state=MissionState.CANCEL_REQUESTED)
            )

    h.transport.callback = revoke
    result = await h.run()
    assert result.reason == RuntimeReason.AUTHORITY_DENIED
    assert not h.tool.executions and not h.store.claims
    await db.assert_spent(1, 1000)


async def test_real_conservative_failure_settlement(runtime_db):
    db = runtime_db
    h = db.harness([RuntimeError(KEY)])
    result = await h.run()
    assert result.reason == RuntimeReason.PROVIDER_FAILED
    await db.assert_spent(1, 1000)
    rows = await db.reservations()
    assert rows[0].status == ReservationStatus.SETTLED
    assert not rows[0].cost_measured
    assert KEY not in json.dumps([row.details for row in await db.audits()])


async def test_composed_real_authority_permit_and_budget_roundtrip(authority):  # noqa: F811
    # Both provider and tool are synthetic. The authority snapshot, decisions,
    # permit claim, outcomes, reservations and trace commits are actual DB work.
    mission = await authority.executing()
    sessions = authority.ledger.sessions
    async with sessions() as session, session.begin():
        loaded = await load_runtime_snapshot(
            session,
            actor=mission.warrant.principal,
            mission_id=mission.spec.id,
        )
    assert loaded is not None
    _, snapshot = loaded
    binding, provider, _ = configuration(
        mission,
        authority_epoch=snapshot.authority_epoch,
        max_cost_microusd_per_request=20,
        input_price_microusd_per_million=100,
        output_price_microusd_per_million=100,
        max_model_requests=10,
        max_steps=10,
        max_elapsed_seconds=100,
    )
    source = LiveRuntimePolicySource(load_runtime_snapshot, ProtectedProviderRegistry((provider,)))
    runtime_authority = PostgresRuntimeAuthority(sessions, source)
    runtime_ledger = PostgresRuntimeLedger(sessions, runtime_authority)
    db = RuntimeDBFixture(
        authority.ledger, mission, binding, provider, runtime_authority, runtime_ledger
    )
    h = db.harness([response(), response(candidate="Fixture candidate")])
    h.runtime = replace(
        h.runtime,
        tools=replace(
            h.runtime.tools,
            authorizations=PostgresToolAuthorizationFactory(sessions),
        ),
    )
    result = await h.run()
    assert result.reason == RuntimeReason.CANDIDATE, [
        {key: row.details.get(key) for key in ("phase", "reason", "decision_id", "permit_id")}
        for row in await db.audits()
    ]
    assert len(h.tool.executions) == 1
    rows = await db.reservations()
    assert len(rows) == 3 and all(row.status == ReservationStatus.SETTLED for row in rows)
    await db.assert_spent(3, 50)
    async with sessions() as session:
        permits = tuple(
            await session.scalars(
                select(AuthorityPermit).where(AuthorityPermit.tenant_id == binding.tenant_id)
            )
        )
        assert len(permits) == 1
        assert permits[0].state == "settled"
        assert permits[0].result_digest
    traces = await db.audits()
    audit_json = json.dumps([row.details for row in traces])
    assert CONTEXT not in audit_json and KEY not in audit_json
    assert "Fixture content" not in audit_json and "Fixture candidate" not in audit_json
