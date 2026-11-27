from datetime import UTC, date, datetime, timedelta, timezone
from uuid import uuid4

import pytest
from aeo_contracts.budgets import (
    MAX_BUDGET_UNIT,
    AccountSpec,
    BudgetScope,
    BudgetSettlement,
    BudgetUnits,
    ReservationRequest,
    utc_month_start,
)
from pydantic import ValidationError

DIGEST = "sha256:" + "a" * 64


def units(**changes):
    return BudgetUnits(**({"cost_microusd": 10, "requests": 1, "steps": 1, "seconds": 2} | changes))


@pytest.mark.parametrize("invalid", [-1, 1.5, True, "1", MAX_BUDGET_UNIT + 1])
def test_units_are_bounded_nonnegative_integers(invalid):
    with pytest.raises(ValidationError):
        units(cost_microusd=invalid)


@pytest.mark.parametrize("field", ["requests", "steps", "seconds"])
def test_reservation_requires_all_hard_caps_even_without_measured_cost(field):
    with pytest.raises(ValidationError):
        ReservationRequest(
            tenant_id=uuid4(),
            goal_id=uuid4(),
            goal_version=1,
            mission_id=uuid4(),
            operation_id=uuid4(),
            action_digest=DIGEST,
            amount=units(**{field: 0}),
            lease_seconds=30,
        )


def test_unknown_cost_can_use_zero_monetary_cap_with_hard_caps():
    request = ReservationRequest(
        tenant_id=uuid4(),
        goal_id=uuid4(),
        goal_version=1,
        mission_id=uuid4(),
        operation_id=uuid4(),
        action_digest=DIGEST,
        amount=units(cost_microusd=0),
        lease_seconds=30,
    )
    assert request.amount.cost_microusd == 0
    with pytest.raises(ValidationError):
        request.amount = units()


def test_account_scope_cannot_misattribute_month_or_tenant():
    tenant_id = uuid4()
    with pytest.raises(ValidationError):
        AccountSpec(
            tenant_id=tenant_id,
            scope=BudgetScope.TENANT_MONTH,
            scope_id=uuid4(),
            goal_id=None,
            goal_version=None,
            month_start=date(2026, 1, 1),
            limits=units(),
        )
    with pytest.raises(ValidationError):
        AccountSpec(
            tenant_id=tenant_id,
            scope=BudgetScope.TENANT_MONTH,
            scope_id=tenant_id,
            goal_id=None,
            goal_version=None,
            month_start=date(2026, 1, 2),
            limits=units(),
        )
    with pytest.raises(ValidationError):
        AccountSpec(
            tenant_id=tenant_id,
            scope=BudgetScope.MISSION,
            scope_id=uuid4(),
            goal_id=uuid4(),
            goal_version=1,
            month_start=date(2026, 1, 1),
            limits=units(),
        )


def test_started_attempt_cannot_settle_zero_requests_or_steps():
    for field in ("requests", "steps"):
        with pytest.raises(ValidationError):
            BudgetSettlement(
                actual=units(**{field: 0}), cost_measured=False, evidence_digest=DIGEST
            )


def test_month_is_attributed_in_utc():
    local = datetime(2026, 2, 1, 1, tzinfo=timezone(timedelta(hours=7)))
    assert utc_month_start(local) == date(2026, 1, 1)
    assert utc_month_start(datetime(2026, 2, 1, tzinfo=UTC)) == date(2026, 2, 1)
    with pytest.raises(ValueError):
        utc_month_start(datetime(2026, 2, 1))
