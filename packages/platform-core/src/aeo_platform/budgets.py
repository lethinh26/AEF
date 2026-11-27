"""Transactional PostgreSQL budget ledger.

All writes must participate in a caller-owned transaction. The caller must
commit before using a newly reserved/started result. This module does not
grant identity, policy authorization, or permission to run a tool.
"""

from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from hashlib import sha256
from json import dumps
from uuid import UUID, uuid4

from aeo_contracts.budgets import (
    UNIT_FIELDS,
    AccountSpec,
    BudgetScope,
    BudgetSettlement,
    BudgetUnits,
    ClaimResult,
    ReleaseReason,
    ReservationRequest,
    ReservationStatus,
    ReservationView,
    utc_month_start,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from aeo_platform.budget_models import BudgetAccount, BudgetReservation
from aeo_platform.models import Goal, Organization


class BudgetErrorCode(StrEnum):
    UNKNOWN_TENANT = "unknown_tenant"
    MISSING_ACCOUNT = "missing_account"
    ACCOUNT_CONFLICT = "account_conflict"
    ACCOUNT_BLOCKED = "account_blocked"
    LIMIT_EXCEEDED = "limit_exceeded"
    UNKNOWN_RESERVATION = "unknown_reservation"
    REQUEST_CONFLICT = "request_conflict"
    INVALID_STATE = "invalid_state"
    LEASE_EXPIRED = "lease_expired"
    GOAL_VERSION_CHANGED = "goal_version_changed"
    INVALID_SETTLEMENT = "invalid_settlement"
    LEDGER_INCONSISTENT = "ledger_inconsistent"


class BudgetError(ValueError):
    """Stable error codes; no input payloads, identifiers or secrets in messages."""

    def __init__(self, code: BudgetErrorCode):
        self.code = code
        super().__init__(code.value)


def _request_digest(request: ReservationRequest) -> str:
    payload = dumps(
        request.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return "sha256:" + sha256(payload.encode("utf-8")).hexdigest()


def _units(row: object, prefix: str) -> BudgetUnits:
    return BudgetUnits(**{unit: getattr(row, f"{prefix}_{unit}") for unit in UNIT_FIELDS})


def _fields(amount: BudgetUnits, prefix: str) -> dict[str, int]:
    return {f"{prefix}_{unit}": getattr(amount, unit) for unit in UNIT_FIELDS}


def _view(row: BudgetReservation) -> ReservationView:
    settlement = (
        BudgetSettlement(
            actual=_units(row, "actual"),
            cost_measured=row.cost_measured,
            evidence_digest=row.evidence_digest,
        )
        if row.status in (ReservationStatus.SETTLED, ReservationStatus.OVERRUN)
        else None
    )
    return ReservationView(
        id=row.id,
        tenant_id=row.tenant_id,
        goal_id=row.goal_id,
        goal_version=row.goal_version,
        mission_id=row.mission_id,
        operation_id=row.operation_id,
        action_digest=row.action_digest,
        month_start=row.month_start,
        amount=_units(row, "hold"),
        status=row.status,
        created_at=row.created_at,
        expires_at=row.expires_at,
        claim_id=row.claim_id,
        started_at=row.started_at,
        finished_at=row.finished_at,
        release_reason=row.release_reason,
        settlement=settlement,
    )


async def _lock_tenant(session: AsyncSession, tenant_id: UUID) -> None:
    if not session.in_transaction():
        raise RuntimeError("budget operations require a caller-owned transaction")
    # PostgreSQL FOR NO KEY UPDATE: serializes budget transitions per tenant
    # while allowing foreign-key KEY SHARE locks. All ledger writers use this
    # lock first, before taking goal/account/reservation locks.
    tenant = await session.scalar(
        select(Organization.id).where(Organization.id == tenant_id).with_for_update(key_share=True)
    )
    if tenant is None:
        raise BudgetError(BudgetErrorCode.UNKNOWN_TENANT)


async def _clock(session: AsyncSession) -> datetime:
    now = await session.scalar(select(func.clock_timestamp()))
    if now is None or now.tzinfo is None or now.utcoffset() is None:
        raise BudgetError(BudgetErrorCode.LEDGER_INCONSISTENT)
    return now.astimezone(UTC)


async def _check_goal(
    session: AsyncSession, tenant_id: UUID, goal_id: UUID, goal_version: int
) -> None:
    # Hold a shared goal row lock until commit so a version change cannot race
    # authorization of this reservation/start. Broader charter eligibility and
    # active warrant checks remain the policy gateway's responsibility.
    version = await session.scalar(
        select(Goal.current_version)
        .where(Goal.tenant_id == tenant_id, Goal.id == goal_id)
        .with_for_update(read=True)
    )
    if version != goal_version:
        raise BudgetError(BudgetErrorCode.GOAL_VERSION_CHANGED)


async def _find_account(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    scope: BudgetScope,
    scope_id: UUID,
    month_start: date | None,
) -> BudgetAccount | None:
    return await session.scalar(
        select(BudgetAccount)
        .where(
            BudgetAccount.tenant_id == tenant_id,
            BudgetAccount.scope == scope,
            BudgetAccount.scope_id == scope_id,
            BudgetAccount.month_start == month_start,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def provision_budget_account(session: AsyncSession, spec: AccountSpec) -> UUID:
    """Trusted owner/platform provisioning only. Never expose to an agent.

    Replays with identical limits return the original account. No reset,
    replacement, quota increase or unblock is provided by this interface.
    """
    await _lock_tenant(session, spec.tenant_id)
    if spec.goal_id is not None:
        await _check_goal(session, spec.tenant_id, spec.goal_id, spec.goal_version)
    existing = await _find_account(
        session,
        tenant_id=spec.tenant_id,
        scope=spec.scope,
        scope_id=spec.scope_id,
        month_start=spec.month_start,
    )
    if existing is not None:
        if (
            existing.goal_id != spec.goal_id
            or existing.goal_version != spec.goal_version
            or _units(existing, "limit") != spec.limits
        ):
            raise BudgetError(BudgetErrorCode.ACCOUNT_CONFLICT)
        return existing.id
    account = BudgetAccount(
        id=uuid4(),
        tenant_id=spec.tenant_id,
        scope=spec.scope,
        scope_id=spec.scope_id,
        goal_id=spec.goal_id,
        goal_version=spec.goal_version,
        month_start=spec.month_start,
        **_fields(spec.limits, "limit"),
    )
    session.add(account)
    await session.flush()
    return account.id


async def _reserve_accounts(
    session: AsyncSession, request: ReservationRequest, month_start: date
) -> tuple[BudgetAccount, BudgetAccount, BudgetAccount]:
    keys = (
        (BudgetScope.TENANT_MONTH, request.tenant_id, None, month_start),
        (BudgetScope.GOAL_MONTH, request.goal_id, request.goal_id, month_start),
        (BudgetScope.MISSION, request.mission_id, request.goal_id, None),
    )
    accounts = []
    for scope, scope_id, goal_id, month in keys:
        account = await _find_account(
            session, tenant_id=request.tenant_id, scope=scope, scope_id=scope_id, month_start=month
        )
        if account is None or account.goal_id != goal_id:
            raise BudgetError(BudgetErrorCode.MISSING_ACCOUNT)
        expected_version = request.goal_version if goal_id is not None else None
        if account.goal_version != expected_version:
            raise BudgetError(BudgetErrorCode.GOAL_VERSION_CHANGED)
        accounts.append(account)
    return accounts[0], accounts[1], accounts[2]


def _validate_available(accounts: tuple[BudgetAccount, ...], amount: BudgetUnits) -> None:
    for account in accounts:
        if account.blocked:
            raise BudgetError(BudgetErrorCode.ACCOUNT_BLOCKED)
        for unit in UNIT_FIELDS:
            if getattr(account, f"reserved_{unit}") + getattr(account, f"spent_{unit}") + getattr(
                amount, unit
            ) > getattr(account, f"limit_{unit}"):
                raise BudgetError(BudgetErrorCode.LIMIT_EXCEEDED)


def _next_month(now: datetime) -> datetime:
    if now.month == 12:
        return datetime(now.year + 1, 1, 1, tzinfo=UTC)
    return datetime(now.year, now.month + 1, 1, tzinfo=UTC)


async def reserve_budget(session: AsyncSession, request: ReservationRequest) -> ReservationView:
    """Atomically hold all hard units in tenant/month, goal/month and mission.

    Idempotency is scoped by (tenant, operation_id). Replay returns the
    existing state, never a fresh grant. Missing/blocked accounts or any
    exhausted dimension deny the entire reservation without changing balances.
    """
    await _lock_tenant(session, request.tenant_id)
    digest = _request_digest(request)
    existing = await session.scalar(
        select(BudgetReservation)
        .where(
            BudgetReservation.tenant_id == request.tenant_id,
            BudgetReservation.operation_id == request.operation_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if existing is not None:
        if existing.request_digest != digest:
            raise BudgetError(BudgetErrorCode.REQUEST_CONFLICT)
        return _view(existing)

    await _check_goal(session, request.tenant_id, request.goal_id, request.goal_version)
    now = await _clock(session)
    month = utc_month_start(now)
    accounts = await _reserve_accounts(session, request, month)
    _validate_available(accounts, request.amount)
    # Use a fresh clock after acquiring locks; do not reserve against the
    # previous month after waiting across the UTC boundary.
    now = await _clock(session)
    if utc_month_start(now) != month:
        raise BudgetError(BudgetErrorCode.LEASE_EXPIRED)
    row = BudgetReservation(
        id=uuid4(),
        tenant_id=request.tenant_id,
        goal_id=request.goal_id,
        goal_version=request.goal_version,
        mission_id=request.mission_id,
        operation_id=request.operation_id,
        action_digest=request.action_digest,
        request_digest=digest,
        month_start=month,
        tenant_account_id=accounts[0].id,
        goal_account_id=accounts[1].id,
        mission_account_id=accounts[2].id,
        status=ReservationStatus.RESERVED,
        created_at=now,
        expires_at=min(now + timedelta(seconds=request.lease_seconds), _next_month(now)),
        **_fields(request.amount, "hold"),
    )
    for account in accounts:
        for unit in UNIT_FIELDS:
            key = f"reserved_{unit}"
            setattr(account, key, getattr(account, key) + getattr(request.amount, unit))
    session.add(row)
    await session.flush()
    return _view(row)


async def _locked_reservation(
    session: AsyncSession, tenant_id: UUID, reservation_id: UUID
) -> BudgetReservation:
    row = await session.scalar(
        select(BudgetReservation)
        .where(BudgetReservation.tenant_id == tenant_id, BudgetReservation.id == reservation_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise BudgetError(BudgetErrorCode.UNKNOWN_RESERVATION)
    return row


async def _locked_accounts(
    session: AsyncSession, row: BudgetReservation
) -> tuple[BudgetAccount, ...]:
    ids = (row.tenant_account_id, row.goal_account_id, row.mission_account_id)
    accounts = tuple(
        await session.scalars(
            select(BudgetAccount)
            .where(BudgetAccount.tenant_id == row.tenant_id, BudgetAccount.id.in_(ids))
            .order_by(BudgetAccount.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    keyed = {account.id: account for account in accounts}
    expected = (
        (row.tenant_account_id, BudgetScope.TENANT_MONTH, row.tenant_id, None, row.month_start),
        (row.goal_account_id, BudgetScope.GOAL_MONTH, row.goal_id, row.goal_id, row.month_start),
        (row.mission_account_id, BudgetScope.MISSION, row.mission_id, row.goal_id, None),
    )
    for account_id, scope, scope_id, goal_id, month in expected:
        account = keyed.get(account_id)
        if (
            account is None
            or account.scope != scope
            or account.scope_id != scope_id
            or account.goal_id != goal_id
            or account.goal_version != (row.goal_version if goal_id is not None else None)
            or account.month_start != month
        ):
            raise BudgetError(BudgetErrorCode.LEDGER_INCONSISTENT)
    if len(accounts) != 3:
        raise BudgetError(BudgetErrorCode.LEDGER_INCONSISTENT)
    # Detect an inconsistent balance before writing any transitions.
    for account in accounts:
        for unit in UNIT_FIELDS:
            if getattr(account, f"reserved_{unit}") < getattr(row, f"hold_{unit}"):
                raise BudgetError(BudgetErrorCode.LEDGER_INCONSISTENT)
    return accounts


async def claim_budget(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    reservation_id: UUID,
    claim_id: UUID,
    action_digest: str,
) -> ClaimResult:
    """Consume the right to start once. A replay cannot start another action.

    The actual tool must also pass its own live policy/permit checks. Claim
    should be in the same transaction as durable action intent and permit claim.
    """
    await _lock_tenant(session, tenant_id)
    row = await _locked_reservation(session, tenant_id, reservation_id)
    if row.action_digest != action_digest:
        raise BudgetError(BudgetErrorCode.REQUEST_CONFLICT)
    if row.status != ReservationStatus.RESERVED:
        if row.claim_id == claim_id and row.status in (
            ReservationStatus.STARTED,
            ReservationStatus.SETTLED,
            ReservationStatus.OVERRUN,
        ):
            return ClaimResult(newly_started=False, reservation=_view(row))
        raise BudgetError(BudgetErrorCode.INVALID_STATE)
    await _check_goal(session, tenant_id, row.goal_id, row.goal_version)
    accounts = await _locked_accounts(session, row)
    if any(account.blocked for account in accounts):
        raise BudgetError(BudgetErrorCode.ACCOUNT_BLOCKED)
    now = await _clock(session)
    if now >= row.expires_at or utc_month_start(now) != row.month_start:
        raise BudgetError(BudgetErrorCode.LEASE_EXPIRED)
    row.status = ReservationStatus.STARTED
    row.claim_id = claim_id
    row.started_at = now
    await session.flush()
    return ClaimResult(newly_started=True, reservation=_view(row))


async def _release_locked(
    session: AsyncSession, row: BudgetReservation, reason: ReleaseReason
) -> ReservationView:
    if row.status == ReservationStatus.RELEASED:
        if row.release_reason != reason:
            raise BudgetError(BudgetErrorCode.REQUEST_CONFLICT)
        return _view(row)
    if row.status != ReservationStatus.RESERVED:
        # Once execution might have started, expiry is not evidence of no usage.
        raise BudgetError(BudgetErrorCode.INVALID_STATE)
    accounts = await _locked_accounts(session, row)
    now = await _clock(session)
    if reason is ReleaseReason.LEASE_EXPIRED and now < row.expires_at:
        raise BudgetError(BudgetErrorCode.INVALID_STATE)
    for account in accounts:
        for unit in UNIT_FIELDS:
            key = f"reserved_{unit}"
            setattr(account, key, getattr(account, key) - getattr(row, f"hold_{unit}"))
    row.status = ReservationStatus.RELEASED
    row.release_reason = reason
    row.finished_at = now
    await session.flush()
    return _view(row)


async def release_budget(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    reservation_id: UUID,
    reason: ReleaseReason = ReleaseReason.CANCELLED_BEFORE_START,
) -> ReservationView:
    """Release only an unclaimed reservation; never refund an uncertain start."""
    # Avoid treating arbitrary strings as an expiry/cancellation reason.
    if not isinstance(reason, ReleaseReason):
        raise ValueError("invalid release reason")
    await _lock_tenant(session, tenant_id)
    row = await _locked_reservation(session, tenant_id, reservation_id)
    return await _release_locked(session, row, reason)


async def recover_expired_reservations(
    session: AsyncSession, *, tenant_id: UUID, limit: int = 100
) -> tuple[UUID, ...]:
    """Reclaim only expired, never-started holds; bounded and restart-safe."""
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("recovery batch limit must be 1 to 1000")
    await _lock_tenant(session, tenant_id)
    now = await _clock(session)
    rows = tuple(
        await session.scalars(
            select(BudgetReservation)
            .where(
                BudgetReservation.tenant_id == tenant_id,
                BudgetReservation.status == ReservationStatus.RESERVED,
                BudgetReservation.expires_at <= now,
            )
            .order_by(BudgetReservation.expires_at, BudgetReservation.id)
            .limit(limit)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    for row in rows:
        await _release_locked(session, row, ReleaseReason.LEASE_EXPIRED)
    return tuple(row.id for row in rows)


async def settle_budget(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    reservation_id: UUID,
    claim_id: UUID,
    settlement: BudgetSettlement,
) -> ReservationView:
    """Record actual usage once, release unused hold, and charge all scopes.

    External overrun is not hidden: settle actual usage, mark OVERRUN, and
    block new holds/claims for every affected account. Existing claimed
    reservations may still be reconciled. No automatic unblock is provided.
    """
    await _lock_tenant(session, tenant_id)
    row = await _locked_reservation(session, tenant_id, reservation_id)
    if row.claim_id != claim_id:
        raise BudgetError(BudgetErrorCode.INVALID_STATE)
    if row.status in (ReservationStatus.SETTLED, ReservationStatus.OVERRUN):
        view = _view(row)
        if view.settlement != settlement:
            raise BudgetError(BudgetErrorCode.REQUEST_CONFLICT)
        return view
    if row.status != ReservationStatus.STARTED:
        raise BudgetError(BudgetErrorCode.INVALID_STATE)
    if not settlement.cost_measured and settlement.actual.cost_microusd < row.hold_cost_microusd:
        raise BudgetError(BudgetErrorCode.INVALID_SETTLEMENT)
    accounts = await _locked_accounts(session, row)
    now = await _clock(session)
    overrun = any(
        getattr(settlement.actual, unit) > getattr(row, f"hold_{unit}") for unit in UNIT_FIELDS
    )
    for account in accounts:
        for unit in UNIT_FIELDS:
            reserved_key, spent_key = f"reserved_{unit}", f"spent_{unit}"
            setattr(
                account, reserved_key, getattr(account, reserved_key) - getattr(row, f"hold_{unit}")
            )
            setattr(
                account, spent_key, getattr(account, spent_key) + getattr(settlement.actual, unit)
            )
        if overrun:
            account.blocked = True
    for key, value in _fields(settlement.actual, "actual").items():
        setattr(row, key, value)
    row.status = ReservationStatus.OVERRUN if overrun else ReservationStatus.SETTLED
    row.cost_measured = settlement.cost_measured
    row.evidence_digest = settlement.evidence_digest
    row.finished_at = now
    await session.flush()
    return _view(row)


async def get_budget_reservation(
    session: AsyncSession, *, tenant_id: UUID, reservation_id: UUID
) -> ReservationView | None:
    """Tenant-scoped lookup for a trusted reconciliation caller; not a grant."""
    row = await session.scalar(
        select(BudgetReservation)
        .where(BudgetReservation.tenant_id == tenant_id, BudgetReservation.id == reservation_id)
        .execution_options(populate_existing=True)
    )
    return _view(row) if row is not None else None
