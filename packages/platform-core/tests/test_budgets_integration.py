"""Opt-in integration tests. Run only against a disposable, migrated PostgreSQL DB."""

import asyncio
import os
from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest
from aeo_contracts.budgets import (
    UNIT_FIELDS,
    AccountSpec,
    BudgetScope,
    BudgetSettlement,
    BudgetUnits,
    ReleaseReason,
    ReservationRequest,
    ReservationStatus,
    utc_month_start,
)
from aeo_platform.budget_models import BudgetAccount, BudgetReservation
from aeo_platform.budgets import (
    BudgetError,
    BudgetErrorCode,
    claim_budget,
    get_budget_reservation,
    provision_budget_account,
    recover_expired_reservations,
    release_budget,
    reserve_budget,
    settle_budget,
)
from aeo_platform.models import Goal, Organization, User
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

DATABASE_URL = os.getenv("AEO_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not DATABASE_URL, reason="Set AEO_TEST_DATABASE_URL to a disposable migrated PostgreSQL DB"
)
DIGEST = "sha256:" + "a" * 64
EVIDENCE = "sha256:" + "b" * 64


def units(cost=0, requests=1, steps=1, seconds=1):
    return BudgetUnits(cost_microusd=cost, requests=requests, steps=steps, seconds=seconds)


LIMITS = units(cost=100, requests=10, steps=10, seconds=10)


@dataclass
class Harness:
    sessions: async_sessionmaker[AsyncSession]
    tenant: UUID
    goal: UUID
    mission: UUID
    month: object

    async def run(self, operation, *args, **kwargs):
        async with self.sessions() as session:
            async with session.begin():
                return await operation(session, *args, **kwargs)

    def request(self, amount=LIMITS, **changes):
        return ReservationRequest(
            **(
                dict(
                    tenant_id=self.tenant,
                    goal_id=self.goal,
                    goal_version=1,
                    mission_id=self.mission,
                    operation_id=uuid4(),
                    action_digest=DIGEST,
                    amount=amount,
                    lease_seconds=30,
                )
                | changes
            )
        )

    async def provision_mission(self, mission, limits=LIMITS):
        return await self.run(
            provision_budget_account,
            AccountSpec(
                tenant_id=self.tenant,
                scope=BudgetScope.MISSION,
                scope_id=mission,
                goal_id=self.goal,
                goal_version=1,
                month_start=None,
                limits=limits,
            ),
        )

    async def reserve(self, request=None):
        return await self.run(reserve_budget, request or self.request())

    async def claim(self, reservation, claim_id=None, **changes):
        return await self.run(
            claim_budget,
            **(
                dict(
                    tenant_id=self.tenant,
                    reservation_id=reservation.id,
                    claim_id=claim_id or uuid4(),
                    action_digest=DIGEST,
                )
                | changes
            ),
        )

    async def release(self, reservation, **changes):
        return await self.run(
            release_budget,
            **(dict(tenant_id=self.tenant, reservation_id=reservation.id) | changes),
        )

    async def settle(self, reservation, claim_id, actual, *, measured=True, evidence=EVIDENCE):
        return await self.run(
            settle_budget,
            tenant_id=self.tenant,
            reservation_id=reservation.id,
            claim_id=claim_id,
            settlement=BudgetSettlement(
                actual=actual, cost_measured=measured, evidence_digest=evidence
            ),
        )

    async def accounts(self):
        async with self.sessions() as session:
            return tuple(
                await session.scalars(
                    select(BudgetAccount).where(BudgetAccount.tenant_id == self.tenant)
                )
            )

    async def assert_balances(self, reserved, spent, *, blocked=False):
        accounts = await self.accounts()
        assert len(accounts) == 3
        for account in accounts:
            assert account.blocked is blocked
            for unit in UNIT_FIELDS:
                assert getattr(account, f"reserved_{unit}") == getattr(reserved, unit)
                assert getattr(account, f"spent_{unit}") == getattr(spent, unit)


ZERO = units(requests=0, steps=0, seconds=0)


@pytest.fixture
async def ledger():
    engine = create_async_engine(DATABASE_URL, hide_parameters=True)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    tenant, owner, goal, mission = (uuid4() for _ in range(4))
    try:
        async with sessions() as session:
            async with session.begin():
                session.add(
                    Organization(id=tenant, slug=f"budget-{tenant.hex}", name="Budget test")
                )
                session.add(
                    User(id=owner, email=f"{owner.hex}@example.invalid", display_name="Budget test")
                )
                await session.flush()
                session.add(
                    Goal(
                        id=goal,
                        tenant_id=tenant,
                        owner_id=owner,
                        status="active",
                        current_version=1,
                    )
                )
                await session.flush()
                month = utc_month_start(await session.scalar(select(func.clock_timestamp())))
                for scope, scope_id, goal_id, period in (
                    (BudgetScope.TENANT_MONTH, tenant, None, month),
                    (BudgetScope.GOAL_MONTH, goal, goal, month),
                    (BudgetScope.MISSION, mission, goal, None),
                ):
                    await provision_budget_account(
                        session,
                        AccountSpec(
                            tenant_id=tenant,
                            scope=scope,
                            scope_id=scope_id,
                            goal_id=goal_id,
                            goal_version=1 if goal_id is not None else None,
                            month_start=period,
                            limits=LIMITS,
                        ),
                    )
        yield Harness(sessions, tenant, goal, mission, month)
    finally:
        try:
            async with sessions() as session:
                async with session.begin():
                    for model, predicate in (
                        (BudgetReservation, BudgetReservation.tenant_id == tenant),
                        (BudgetAccount, BudgetAccount.tenant_id == tenant),
                        (Goal, Goal.tenant_id == tenant),
                        (User, User.id == owner),
                        (Organization, Organization.id == tenant),
                    ):
                        await session.execute(model.__table__.delete().where(predicate))
        finally:
            await engine.dispose()


async def test_concurrent_reservations_serialize_all_scopes(ledger):
    # Real PostgreSQL transactions and independent connections. Two 60-unit
    # holds cannot both pass the 100-unit cap, even in different missions.
    second = uuid4()
    await ledger.provision_mission(second)
    amount = units(cost=60, requests=6, steps=6, seconds=6)

    async def compete(request):
        try:
            return await ledger.reserve(request)
        except BudgetError as exc:
            return exc.code

    results = await asyncio.wait_for(
        asyncio.gather(
            compete(ledger.request(amount)), compete(ledger.request(amount, mission_id=second))
        ),
        timeout=15,
    )
    assert results.count(BudgetErrorCode.LIMIT_EXCEEDED) == 1
    winner = next(item for item in results if not isinstance(item, BudgetErrorCode))
    accounts = await ledger.accounts()
    assert len(accounts) == 4
    for account in accounts:
        expected = (
            0
            if account.scope == BudgetScope.MISSION and account.scope_id != winner.mission_id
            else 60
        )
        assert account.reserved_cost_microusd == expected
        assert account.spent_cost_microusd == 0
    await ledger.release(winner)
    assert all(account.reserved_cost_microusd == 0 for account in await ledger.accounts())


async def test_hard_caps_deny_zero_cost_race(ledger):
    # Cost unavailable is not unlimited autonomy.
    amount = units(requests=6, steps=6, seconds=6)
    first = await ledger.reserve(ledger.request(amount))
    with pytest.raises(BudgetError) as exc:
        await ledger.reserve(ledger.request(amount))
    assert exc.value.code == BudgetErrorCode.LIMIT_EXCEEDED
    await ledger.assert_balances(amount, ZERO)
    await ledger.release(first)
    await ledger.assert_balances(ZERO, ZERO)


@pytest.mark.parametrize(
    "amount", [units(requests=11), units(steps=11), units(seconds=11), units(cost=101)]
)
async def test_each_dimension_is_independent_and_no_partial_hold(ledger, amount):
    with pytest.raises(BudgetError) as exc:
        await ledger.reserve(ledger.request(amount))
    assert exc.value.code == BudgetErrorCode.LIMIT_EXCEEDED
    await ledger.assert_balances(ZERO, ZERO)


async def test_concurrent_identical_operation_is_single_hold_and_replay_is_bound(ledger):
    request = ledger.request(units(cost=40, requests=4, steps=4, seconds=4))
    first, second = await asyncio.wait_for(
        asyncio.gather(ledger.reserve(request), ledger.reserve(request)), timeout=15
    )
    assert first == second
    await ledger.assert_balances(request.amount, ZERO)
    changed = request.model_copy(update={"action_digest": EVIDENCE})
    with pytest.raises(BudgetError) as exc:
        await ledger.reserve(changed)
    assert exc.value.code == BudgetErrorCode.REQUEST_CONFLICT
    await ledger.release(first)
    replay = await ledger.reserve(request)
    assert replay.id == first.id and replay.status is ReservationStatus.RELEASED
    await ledger.assert_balances(ZERO, ZERO)


async def test_concurrent_release_is_idempotent(ledger):
    reservation = await ledger.reserve()
    first, second = await asyncio.wait_for(
        asyncio.gather(ledger.release(reservation), ledger.release(reservation)), timeout=15
    )
    assert first == second
    assert first.status is ReservationStatus.RELEASED
    await ledger.assert_balances(ZERO, ZERO)


async def test_claim_and_release_race_has_one_winner(ledger):
    reservation = await ledger.reserve()
    claim_id = uuid4()

    async def attempt(operation):
        try:
            return await operation
        except BudgetError as exc:
            return exc.code

    claimed, released = await asyncio.wait_for(
        asyncio.gather(
            attempt(ledger.claim(reservation, claim_id)),
            attempt(ledger.release(reservation)),
        ),
        timeout=15,
    )
    if claimed is BudgetErrorCode.INVALID_STATE:
        assert released.status is ReservationStatus.RELEASED
        await ledger.assert_balances(ZERO, ZERO)
    else:
        assert claimed.newly_started and released is BudgetErrorCode.INVALID_STATE
        await ledger.assert_balances(LIMITS, ZERO)
        await ledger.settle(reservation, claim_id, units())
        await ledger.assert_balances(ZERO, units())


async def test_claim_once_and_concurrent_settlement_charge_once(ledger):
    reservation = await ledger.reserve()
    claim_id = uuid4()
    claims = await asyncio.wait_for(
        asyncio.gather(ledger.claim(reservation, claim_id), ledger.claim(reservation, claim_id)),
        timeout=15,
    )
    assert sum(claim.newly_started for claim in claims) == 1
    actual = units(cost=25, requests=2, steps=3, seconds=4)
    results = await asyncio.wait_for(
        asyncio.gather(
            ledger.settle(reservation, claim_id, actual),
            ledger.settle(reservation, claim_id, actual),
        ),
        timeout=15,
    )
    assert results[0] == results[1]
    assert results[0].status is ReservationStatus.SETTLED
    await ledger.assert_balances(ZERO, actual)
    with pytest.raises(BudgetError) as exc:
        await ledger.settle(reservation, claim_id, units())
    assert exc.value.code == BudgetErrorCode.REQUEST_CONFLICT
    with pytest.raises(BudgetError) as exc:
        await ledger.settle(reservation, uuid4(), actual)
    assert exc.value.code == BudgetErrorCode.INVALID_STATE


async def test_overrun_records_actual_and_blocks_new_claims_without_refunding_started_work(ledger):
    amount = units(cost=30, requests=3, steps=3, seconds=3)
    reservations = [await ledger.reserve(ledger.request(amount)) for _ in range(3)]
    claim_id, second_id = uuid4(), uuid4()
    await ledger.claim(reservations[0], claim_id)
    await ledger.claim(reservations[1], second_id)
    overrun = units(cost=120, requests=4, steps=4, seconds=4)
    result = await ledger.settle(reservations[0], claim_id, overrun)
    assert result.status is ReservationStatus.OVERRUN
    await ledger.assert_balances(
        units(cost=60, requests=6, steps=6, seconds=6), overrun, blocked=True
    )
    with pytest.raises(BudgetError) as exc:
        await ledger.reserve(ledger.request(units()))
    assert exc.value.code == BudgetErrorCode.ACCOUNT_BLOCKED
    with pytest.raises(BudgetError) as exc:
        await ledger.claim(reservations[2])
    assert exc.value.code == BudgetErrorCode.ACCOUNT_BLOCKED
    await ledger.release(reservations[2])
    await ledger.settle(reservations[1], second_id, units(cost=1))
    await ledger.assert_balances(
        ZERO, units(cost=121, requests=5, steps=5, seconds=5), blocked=True
    )


async def test_unknown_cost_cannot_refund_reserved_money(ledger):
    reservation = await ledger.reserve()
    claim_id = uuid4()
    await ledger.claim(reservation, claim_id)
    with pytest.raises(BudgetError) as exc:
        await ledger.settle(reservation, claim_id, units(cost=99), measured=False)
    assert exc.value.code == BudgetErrorCode.INVALID_SETTLEMENT
    await ledger.assert_balances(LIMITS, ZERO)
    settled = await ledger.settle(reservation, claim_id, units(cost=100), measured=False)
    assert settled.settlement.cost_measured is False
    await ledger.assert_balances(ZERO, units(cost=100))


async def test_expired_recovery_only_releases_unstarted_holds(ledger):
    amount = units(cost=10, requests=2, steps=2, seconds=2)
    # Start one actual claimed reservation, and leave another unclaimed.
    started = await ledger.reserve(ledger.request(amount, lease_seconds=5))
    claim_id = uuid4()
    await ledger.claim(started, claim_id)
    pending = await ledger.reserve(ledger.request(amount, lease_seconds=1))
    with pytest.raises(BudgetError) as exc:
        await ledger.release(pending, reason=ReleaseReason.LEASE_EXPIRED)
    assert exc.value.code == BudgetErrorCode.INVALID_STATE
    # Wait for the database's own lease clock; no caller-supplied clock.
    await asyncio.sleep(5.1)
    with pytest.raises(BudgetError) as exc:
        await ledger.claim(pending)
    assert exc.value.code == BudgetErrorCode.LEASE_EXPIRED
    recovered = await ledger.run(recover_expired_reservations, tenant_id=ledger.tenant)
    assert recovered == (pending.id,)
    assert await ledger.run(recover_expired_reservations, tenant_id=ledger.tenant) == ()
    pending_after = await ledger.run(
        get_budget_reservation, tenant_id=ledger.tenant, reservation_id=pending.id
    )
    assert pending_after.release_reason is ReleaseReason.LEASE_EXPIRED
    await ledger.assert_balances(amount, ZERO)
    with pytest.raises(BudgetError) as exc:
        await ledger.release(started, reason=ReleaseReason.LEASE_EXPIRED)
    assert exc.value.code == BudgetErrorCode.INVALID_STATE
    await ledger.settle(started, claim_id, units(cost=5))
    await ledger.assert_balances(ZERO, units(cost=5))


async def test_missing_mission_account_and_stale_goal_are_fail_closed(ledger):
    with pytest.raises(BudgetError) as exc:
        await ledger.reserve(ledger.request(mission_id=uuid4()))
    assert exc.value.code == BudgetErrorCode.MISSING_ACCOUNT
    with pytest.raises(BudgetError) as exc:
        await ledger.reserve(ledger.request(goal_version=2))
    assert exc.value.code == BudgetErrorCode.GOAL_VERSION_CHANGED
    reservation = await ledger.reserve()
    async with ledger.sessions() as session:
        async with session.begin():
            await session.execute(
                update(Goal).where(Goal.id == ledger.goal).values(current_version=2)
            )
    with pytest.raises(BudgetError) as exc:
        await ledger.claim(reservation)
    assert exc.value.code == BudgetErrorCode.GOAL_VERSION_CHANGED
    # A new charter cannot silently reuse the cap provisioned for version 1.
    with pytest.raises(BudgetError) as exc:
        await ledger.reserve(ledger.request(goal_version=2))
    assert exc.value.code == BudgetErrorCode.GOAL_VERSION_CHANGED
    await ledger.release(reservation)
    await ledger.assert_balances(ZERO, ZERO)


async def test_wrong_tenant_cannot_lookup_or_modify_reservation(ledger):
    reservation = await ledger.reserve()
    other_tenant = uuid4()
    async with ledger.sessions() as session:
        async with session.begin():
            session.add(
                Organization(
                    id=other_tenant, slug=f"budget-{other_tenant.hex}", name="Other tenant"
                )
            )
    try:
        assert (
            await ledger.run(
                get_budget_reservation, tenant_id=other_tenant, reservation_id=reservation.id
            )
            is None
        )
        with pytest.raises(BudgetError) as exc:
            await ledger.release(reservation, tenant_id=other_tenant)
        assert exc.value.code == BudgetErrorCode.UNKNOWN_RESERVATION
        await ledger.assert_balances(LIMITS, ZERO)
    finally:
        async with ledger.sessions() as session:
            async with session.begin():
                await session.execute(
                    Organization.__table__.delete().where(Organization.id == other_tenant)
                )


async def test_caller_transaction_rollback_restores_every_hold(ledger):
    request = ledger.request()
    async with ledger.sessions() as session:
        transaction = await session.begin()
        reservation = await reserve_budget(session, request)
        await transaction.rollback()
    assert (
        await ledger.run(
            get_budget_reservation, tenant_id=ledger.tenant, reservation_id=reservation.id
        )
        is None
    )
    await ledger.assert_balances(ZERO, ZERO)
    retry = await ledger.reserve(request)
    assert retry.status is ReservationStatus.RESERVED


async def test_provision_replay_cannot_increase_or_reset_limits(ledger):
    spec = AccountSpec(
        tenant_id=ledger.tenant,
        scope=BudgetScope.MISSION,
        scope_id=ledger.mission,
        goal_id=ledger.goal,
        goal_version=1,
        month_start=None,
        limits=LIMITS,
    )
    first = await ledger.run(provision_budget_account, spec)
    assert await ledger.run(provision_budget_account, spec) == first
    with pytest.raises(BudgetError) as exc:
        await ledger.run(
            provision_budget_account, spec.model_copy(update={"limits": units(cost=101)})
        )
    assert exc.value.code == BudgetErrorCode.ACCOUNT_CONFLICT
