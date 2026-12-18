"""Owner-visible accounting, not a forecast or authority to spend."""

from uuid import UUID

from aeo_contracts.budgets import UNIT_FIELDS, BudgetScope, ReservationStatus, utc_month_start
from aeo_contracts.goals import GoalSpec
from pydantic import ValidationError
from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from aeo_platform.authority import active_member_role
from aeo_platform.budget_models import BudgetAccount, BudgetReservation
from aeo_platform.budgets import _clock, _lock_tenant
from aeo_platform.goal_models import GoalVersion
from aeo_platform.goals import GoalError, GoalPrincipal, _goal, _spec
from aeo_platform.models import Organization

MAX_ROWS = 10_000


def _inconsistent():
    return GoalError("economics_inconsistent", "Budget ledger requires reconciliation", 409)


async def _authorized_scope(session, principal, spec):
    try:
        assets = {UUID(ref) for ref in spec.asset_scope}
    except ValueError:
        raise _inconsistent() from None
    rows = set(
        await session.scalars(
            text("""
        SELECT a.id FROM identity.assets a
        JOIN identity.asset_acl acl ON acl.tenant_id=a.tenant_id AND acl.asset_id=a.id
        WHERE a.tenant_id=:tenant AND a.id=ANY(CAST(:assets AS uuid[]))
          AND a.status='active' AND acl.principal_type='human_user'
          AND acl.principal_id=:owner AND acl.permission IN ('read','repo_read','observe')
        FOR SHARE OF a, acl
    """),
            {"tenant": principal.tenant_id, "assets": list(assets), "owner": principal.user_id},
        )
    )
    if not assets or rows != assets:
        raise GoalError("goal_scope_not_authorized", "Asset scope is unavailable", 403)


def _zero():
    return dict.fromkeys(UNIT_FIELDS, 0)


def _units(row, prefix):
    values = {unit: getattr(row, f"{prefix}_{unit}") for unit in UNIT_FIELDS}
    if any(type(value) is not int or value < 0 for value in values.values()):
        raise _inconsistent()
    return values


def _add(total, values):
    for unit in UNIT_FIELDS:
        total[unit] += values[unit]


def _strings(values):
    # Exact integer units survive the JavaScript safe-integer boundary.
    return {key: str(value) for key, value in values.items()}


async def goal_economics(session: AsyncSession, principal: GoalPrincipal, goal_id: UUID) -> dict:
    """Current UTC reservation month, counted once at the goal account.

    Tenant-first lock serializes the projection with all ledger writers.
    Never release expired holds, provision accounts, or infer actual invoices.
    """
    if not session.in_transaction():
        raise RuntimeError("economics requires a caller-owned transaction")
    if (
        await session.scalar(select(Organization.id).where(Organization.id == principal.tenant_id))
        is None
    ):
        raise GoalError("goal_not_found", "Goal not found", 404)
    await _lock_tenant(session, principal.tenant_id)
    if await active_member_role(session, principal.tenant_id, principal.user_id) is None:
        raise GoalError("goal_owner_not_authorized", "Active tenant membership is required", 403)
    goal = await _goal(session, principal.tenant_id, goal_id, owner_id=principal.user_id, lock=True)
    await _authorized_scope(session, principal, await _spec(session, goal))
    now = await _clock(session)
    month = utc_month_start(now)
    result = {
        "goal_id": str(goal_id),
        "goal_version": goal.current_version,
        "month_start": month.isoformat(),
        "observed_at": now.isoformat(),
        "status": "not_provisioned",
        "account": None,
        "usage": None,
        "accounting_basis": "reservation_start_month",
    }
    account = await session.scalar(
        select(BudgetAccount)
        .where(
            BudgetAccount.tenant_id == principal.tenant_id,
            BudgetAccount.scope == BudgetScope.GOAL_MONTH,
            BudgetAccount.scope_id == goal_id,
            BudgetAccount.month_start == month,
        )
        .execution_options(populate_existing=True)
    )
    scope = (BudgetReservation.goal_id == goal_id) & (BudgetReservation.month_start == month)
    if account is None:
        if (
            await session.scalar(
                select(BudgetReservation.id)
                .where(BudgetReservation.tenant_id == principal.tenant_id, scope)
                .limit(1)
            )
            is not None
        ):
            raise _inconsistent()
        return result
    if (
        account.goal_id != goal_id
        or not account.goal_version
        or account.goal_version > goal.current_version
    ):
        raise _inconsistent()
    if account.goal_version != goal.current_version:
        version = await session.get(GoalVersion, (goal_id, account.goal_version))
        if version is None or version.tenant_id != principal.tenant_id:
            raise _inconsistent()
        try:
            historical = GoalSpec.model_validate(version.spec)
        except ValidationError:
            raise _inconsistent() from None
        await _authorized_scope(session, principal, historical)

    rows = (
        await session.scalars(
            select(BudgetReservation)
            .where(
                BudgetReservation.tenant_id == principal.tenant_id,
                or_(scope, BudgetReservation.goal_account_id == account.id),
            )
            .limit(MAX_ROWS + 1)
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(rows) > MAX_ROWS:
        raise GoalError(
            "economics_population_limit", "Accounting population exceeds the supported bound", 503
        )
    counts = dict.fromkeys((status.value for status in ReservationStatus), 0)
    unstarted, started, spent = _zero(), _zero(), _zero()
    measured_cost = conservative_cost = expired_started = 0
    for row in rows:
        if (
            row.goal_id != goal_id
            or row.goal_version != account.goal_version
            or row.goal_account_id != account.id
            or row.month_start != month
            or row.status not in counts
        ):
            raise _inconsistent()
        counts[row.status] += 1
        if row.status == ReservationStatus.RESERVED:
            _add(unstarted, _units(row, "hold"))
        elif row.status == ReservationStatus.STARTED:
            _add(started, _units(row, "hold"))
            expired_started += int(row.expires_at <= now)
        elif row.status in (ReservationStatus.SETTLED, ReservationStatus.OVERRUN):
            actual = _units(row, "actual")
            _add(spent, actual)
            if row.cost_measured is True:
                measured_cost += actual["cost_microusd"]
            elif row.cost_measured is False:
                conservative_cost += actual["cost_microusd"]
            else:
                raise _inconsistent()
    reserved = {unit: unstarted[unit] + started[unit] for unit in UNIT_FIELDS}
    limits = _units(account, "limit")
    remaining = {unit: limits[unit] - spent[unit] - reserved[unit] for unit in UNIT_FIELDS}
    if (
        reserved != _units(account, "reserved")
        or spent != _units(account, "spent")
        or (not account.blocked and (counts["overrun"] or any(v < 0 for v in remaining.values())))
    ):
        raise _inconsistent()
    result.update(
        status="current" if account.goal_version == goal.current_version else "stale_charter",
        account={
            "goal_version": account.goal_version,
            "blocked": account.blocked,
            "limits": _strings(limits),
            "reserved": _strings(reserved),
            "spent": _strings(spent),
            "remaining": _strings(remaining),
        },
        usage={
            "counts": counts,
            "unstarted": _strings(unstarted),
            "unreconciled_started": _strings(started),
            "expired_started_count": expired_started,
            "measured_flagged_cost_microusd": str(measured_cost),
            "conservative_cost_microusd": str(conservative_cost),
        },
    )
    return result
