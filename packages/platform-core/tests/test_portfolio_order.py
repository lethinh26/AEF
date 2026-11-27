"""Deterministic scheduling and counterfactual replay, not execution authority."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from aeo_contracts.budgets import BudgetUnits
from aeo_contracts.governance import RiskClass
from aeo_contracts.portfolio import (
    AccountCapacity,
    EstimateBand,
    LeaseState,
    OccupiedResource,
    PlanningSnapshot,
    PrioritySpec,
    RepoAccess,
    ScheduleAction,
    ScheduleCandidate,
    SchedulerConfig,
    ScheduleReason,
)
from aeo_platform.portfolio_order import replay_schedule

NOW = datetime(2026, 1, 1, tzinfo=UTC)
DIGEST = "sha256:" + "a" * 64
FLOOR = BudgetUnits(cost_microusd=10, requests=1, steps=1, seconds=2)
FREE = BudgetUnits(cost_microusd=100, requests=10, steps=10, seconds=100)
R = ScheduleReason
A = ScheduleAction


def u(value):
    return UUID(int=value)


def configuration(**changes):
    return SchedulerConfig(
        **(
            dict(
                mission_slots=3,
                per_goal_slots=2,
                sandbox_slots=3,
                provider_slots=3,
                ci_slots=3,
                admission_floor=FLOOR,
                starvation_seconds=60,
            )
            | changes
        )
    )


def candidate(
    i,
    *,
    goal=None,
    asset=None,
    age=0,
    priority=None,
    access=RepoAccess.WRITE,
    capacity=FREE,
    opportunity=None,
    **changes,
):
    return ScheduleCandidate(
        **(
            dict(
                mission_id=u(i),
                goal_id=u(goal or 100 + i),
                goal_version=1,
                asset_id=u(asset or 200 + i),
                opportunity_id=u(opportunity) if opportunity is not None else None,
                owner_id=u(300),
                mission_row_version=3,
                plan_version=1,
                warrant_version=1,
                policy_version=1,
                authority_epoch=1,
                policy_decision_id=u(400 + i),
                spec_digest=DIGEST,
                warrant_digest=DIGEST,
                queued_at=NOW - timedelta(seconds=age),
                access=access,
                sandbox=True,
                ci=True,
                risk=RiskClass.R1,
                priority_version=1,
                priority=priority or PrioritySpec(),
                capacities=(
                    AccountCapacity(account_id=u(500), remaining=capacity),
                    AccountCapacity(account_id=u(600 + (goal or i)), remaining=FREE),
                    AccountCapacity(account_id=u(700 + i), remaining=FREE),
                ),
            )
            | changes
        )
    )


def snapshot(*candidates, occupied=(), config=None):
    return PlanningSnapshot(
        tenant_id=u(999),
        observed_at=NOW,
        config_version=1,
        config=config or configuration(),
        occupied=occupied,
        candidates=candidates,
    )


def test_age_overrides_newer_normal_priority_but_not_emergency():
    old = candidate(1, age=61, priority=PrioritySpec(priority=0))
    new = candidate(2, age=1, priority=PrioritySpec(priority=100))
    emergency = candidate(3, priority=PrioritySpec(emergency=True))
    results = replay_schedule(snapshot(new, emergency, old))
    assert [result.mission_id for result in results] == [u(3), u(1), u(2)]
    assert results[1].queue_age_seconds == 61


def test_deterministic_replay_independent_of_candidate_order_and_no_grant():
    first = candidate(1)
    second = candidate(2)
    one = replay_schedule(snapshot(first, second))
    two = replay_schedule(snapshot(second, first))
    assert one == two
    assert all(item.lease_id is None and item.mission_event_id is None for item in one)
    limited = replay_schedule(
        snapshot(first, second),
        counterfactual_config=configuration(mission_slots=1, per_goal_slots=1),
    )
    assert [item.action for item in limited] == [A.ALLOCATE, A.WAIT]
    assert limited[1].reason is R.SLOT_CAPACITY
    with pytest.raises(ValueError):
        replay_schedule(
            snapshot(first, second),
            counterfactual_config=configuration(
                admission_floor=BudgetUnits(cost_microusd=11, requests=1, steps=1, seconds=2)
            ),
        )


def test_repo_shared_reads_can_coexist_but_writes_serialize():
    read1 = candidate(1, asset=99, access=RepoAccess.READ)
    read2 = candidate(2, asset=99, access=RepoAccess.READ)
    write = candidate(3, asset=99, access=RepoAccess.WRITE)
    results = replay_schedule(snapshot(read1, read2, write))
    assert [item.reason for item in results] == [R.SELECTED, R.SELECTED, R.REPO_CONFLICT]
    reverse = replay_schedule(
        snapshot(write.model_copy(update={"priority": PrioritySpec(emergency=True)}), read1, read2)
    )
    assert [item.reason for item in reverse] == [R.SELECTED, R.REPO_CONFLICT, R.REPO_CONFLICT]


def test_reconciliation_occupies_slots_and_repo_until_release():
    held = OccupiedResource(
        mission_id=u(10),
        goal_id=u(11),
        asset_id=u(99),
        opportunity_id=None,
        access=RepoAccess.WRITE,
        emergency=False,
        sandbox=True,
        ci=True,
        state=LeaseState.RECONCILIATION_REQUIRED,
    )
    unrelated = candidate(1, asset=98)
    conflict = candidate(2, asset=99)
    result = replay_schedule(snapshot(unrelated, conflict, occupied=(held,)))
    assert [item.reason for item in result] == [R.SELECTED, R.REPO_CONFLICT]
    released = held.model_copy(update={"state": LeaseState.RELEASED})
    assert all(
        item.reason is R.SELECTED
        for item in replay_schedule(snapshot(unrelated, conflict, occupied=(released,)))
    )


@pytest.mark.parametrize("unit", ["cost_microusd", "requests", "steps", "seconds"])
def test_each_virtual_budget_dimension_and_no_partial_reservation(unit):
    capacity = FREE.model_copy(update={unit: getattr(FLOOR, unit)})
    one, two = candidate(1, capacity=capacity), candidate(2, capacity=capacity)
    results = replay_schedule(snapshot(one, two))
    assert [item.reason for item in results] == [R.SELECTED, R.BUDGET_CAPACITY]
    assert [item.budget_capacity_checked for item in results] == [True, True]
    assert all(item.lease_id is None for item in results)


def test_emergency_capacity_and_goal_max_share():
    reserve = configuration(emergency_slots=1)
    one, two, three = candidate(1), candidate(2), candidate(3)
    results = replay_schedule(snapshot(one, two, three, config=reserve))
    assert [item.reason for item in results] == [R.SELECTED, R.SELECTED, R.EMERGENCY_RESERVE]
    shared1, shared2 = candidate(1, goal=90), candidate(2, goal=90)
    other = candidate(3)
    results = replay_schedule(
        snapshot(shared1, shared2, other, config=configuration(per_goal_slots=1))
    )
    assert [item.mission_id for item in results] == [u(1), u(3), u(2)]
    assert results[-1].reason is R.GOAL_SHARE


def test_dependencies_duplicate_opportunity_and_missing_evidence():
    first = candidate(1, opportunity=42)
    duplicate = candidate(2, opportunity=42)
    dependent = candidate(3, unresolved_dependencies=(u(1),))
    unsafe = candidate(4, preflight_block=R.EVIDENCE_REQUIRED, capacities=())
    results = replay_schedule(snapshot(first, duplicate, dependent, unsafe))
    assert {item.mission_id: item.reason for item in results} == {
        u(1): R.SELECTED,
        u(2): R.DUPLICATE_OPPORTUNITY,
        u(3): R.DEPENDENCY_UNMET,
        u(4): R.EVIDENCE_REQUIRED,
    }
    assert results[-1].action is A.GATHER_EVIDENCE


def test_estimates_are_bands_not_claimed_measured_benefit():
    unknown = candidate(1)
    estimated = candidate(
        2,
        priority=PrioritySpec(
            benefit_band=EstimateBand.HIGH,
            cost_band=EstimateBand.LOW,
            confidence_band=EstimateBand.MEDIUM,
        ),
    )
    result = replay_schedule(snapshot(unknown, estimated))
    assert result[0].mission_id == u(2)


def test_emergency_uses_reserved_capacity_without_wasting_another_slot():
    emergency = candidate(1, priority=PrioritySpec(emergency=True))
    normal1, normal2 = candidate(2), candidate(3)
    result = replay_schedule(
        snapshot(emergency, normal1, normal2, config=configuration(emergency_slots=1))
    )
    assert all(item.reason is R.SELECTED for item in result)
    # Reserve must hold in the smaller bottleneck as well.
    result = replay_schedule(
        snapshot(normal1, normal2, config=configuration(emergency_slots=1, provider_slots=2))
    )
    assert [item.reason for item in result] == [R.SELECTED, R.EMERGENCY_RESERVE]
