"""Durable portfolio budget accounts and reservation ledger, using shared Base."""

from datetime import date, datetime
from uuid import UUID

from aeo_contracts.budgets import MAX_BUDGET_UNIT, UNIT_FIELDS
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from aeo_platform.models import Base


class BudgetAccount(Base):
    __tablename__ = "budget_accounts"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_budget_accounts_tenant_id"),
        UniqueConstraint(
            "tenant_id",
            "scope",
            "scope_id",
            "month_start",
            name="uq_budget_accounts_scope",
            postgresql_nulls_not_distinct=True,
        ),
        ForeignKeyConstraint(
            ["tenant_id", "goal_id"],
            ["planning.goals.tenant_id", "planning.goals.id"],
            name="fk_budget_accounts_goal",
        ),
        CheckConstraint(
            """(scope = 'tenant_month' AND scope_id = tenant_id AND goal_id IS NULL
                 AND goal_version IS NULL
                 AND month_start IS NOT NULL AND extract(day from month_start) = 1)
            OR (scope = 'goal_month' AND goal_id IS NOT NULL AND scope_id = goal_id
                 AND goal_version IS NOT NULL AND goal_version > 0
                 AND month_start IS NOT NULL AND extract(day from month_start) = 1)
            OR (scope = 'mission' AND goal_id IS NOT NULL AND goal_version IS NOT NULL
                 AND goal_version > 0 AND month_start IS NULL)""",
            name="ck_budget_accounts_scope",
        ),
        *(
            CheckConstraint(
                f"limit_{unit} BETWEEN 0 AND {MAX_BUDGET_UNIT} AND reserved_{unit} >= 0 "
                f"AND spent_{unit} >= 0 AND "
                f"(blocked OR reserved_{unit}::numeric + spent_{unit}::numeric <= limit_{unit})",
                name=f"ck_budget_accounts_{unit}",
            )
            for unit in UNIT_FIELDS
        ),
        {"schema": "portfolio"},
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("identity.organizations.id"), nullable=False
    )
    scope: Mapped[str] = mapped_column(String(20), nullable=False)
    scope_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    goal_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    goal_version: Mapped[int | None] = mapped_column(Integer)
    month_start: Mapped[date | None] = mapped_column(Date)
    blocked: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    limit_cost_microusd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    limit_requests: Mapped[int] = mapped_column(BigInteger, nullable=False)
    limit_steps: Mapped[int] = mapped_column(BigInteger, nullable=False)
    limit_seconds: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reserved_cost_microusd: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    reserved_requests: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    reserved_steps: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    reserved_seconds: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    spent_cost_microusd: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    spent_requests: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    spent_steps: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    spent_seconds: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class BudgetReservation(Base):
    __tablename__ = "budget_reservations"
    __table_args__ = (
        UniqueConstraint("tenant_id", "operation_id", name="uq_budget_reservations_operation"),
        ForeignKeyConstraint(
            ["tenant_id", "goal_id"],
            ["planning.goals.tenant_id", "planning.goals.id"],
            name="fk_budget_reservations_goal",
        ),
        *(
            ForeignKeyConstraint(
                ["tenant_id", f"{scope}_account_id"],
                ["portfolio.budget_accounts.tenant_id", "portfolio.budget_accounts.id"],
                name=f"fk_budget_reservations_{scope}_account",
            )
            for scope in ("tenant", "goal", "mission")
        ),
        CheckConstraint(
            "tenant_account_id <> goal_account_id AND tenant_account_id <> mission_account_id "
            "AND goal_account_id <> mission_account_id",
            name="ck_budget_reservations_distinct_accounts",
        ),
        CheckConstraint("goal_version > 0", name="ck_budget_reservations_goal_version"),
        CheckConstraint("extract(day from month_start) = 1", name="ck_budget_reservations_month"),
        CheckConstraint("expires_at > created_at", name="ck_budget_reservations_expiry"),
        CheckConstraint(
            "action_digest ~ '^sha256:[0-9a-f]{64}$' AND request_digest ~ '^sha256:[0-9a-f]{64}$'",
            name="ck_budget_reservations_digest",
        ),
        CheckConstraint(
            "evidence_digest IS NULL OR evidence_digest ~ '^sha256:[0-9a-f]{64}$'",
            name="ck_budget_reservations_evidence",
        ),
        *(
            CheckConstraint(
                f"hold_{unit} BETWEEN {0 if unit == 'cost_microusd' else 1} AND {MAX_BUDGET_UNIT} "
                f"AND (actual_{unit} IS NULL OR actual_{unit} BETWEEN "
                f"{1 if unit in ('requests', 'steps') else 0} AND {MAX_BUDGET_UNIT})",
                name=f"ck_budget_reservations_{unit}",
            )
            for unit in UNIT_FIELDS
        ),
        CheckConstraint(
            """(
                status = 'reserved' AND claim_id IS NULL AND started_at IS NULL
                AND finished_at IS NULL AND release_reason IS NULL
                AND evidence_digest IS NULL AND cost_measured IS NULL
                AND actual_cost_microusd IS NULL AND actual_requests IS NULL
                AND actual_steps IS NULL AND actual_seconds IS NULL
            ) OR (
                status = 'started' AND claim_id IS NOT NULL AND started_at IS NOT NULL
                AND finished_at IS NULL AND release_reason IS NULL
                AND evidence_digest IS NULL AND cost_measured IS NULL
                AND actual_cost_microusd IS NULL AND actual_requests IS NULL
                AND actual_steps IS NULL AND actual_seconds IS NULL
            ) OR (
                status = 'released' AND claim_id IS NULL AND started_at IS NULL
                AND finished_at IS NOT NULL AND release_reason IS NOT NULL
                AND release_reason IN ('cancelled_before_start', 'lease_expired')
                AND evidence_digest IS NULL AND cost_measured IS NULL
                AND actual_cost_microusd IS NULL AND actual_requests IS NULL
                AND actual_steps IS NULL AND actual_seconds IS NULL
            ) OR (
                status IN ('settled', 'overrun') AND claim_id IS NOT NULL
                AND started_at IS NOT NULL AND finished_at IS NOT NULL
                AND release_reason IS NULL AND evidence_digest IS NOT NULL
                AND cost_measured IS NOT NULL AND actual_cost_microusd IS NOT NULL
                AND actual_requests IS NOT NULL AND actual_steps IS NOT NULL AND actual_seconds IS NOT NULL
                AND (cost_measured OR actual_cost_microusd >= hold_cost_microusd)
                AND ((status = 'overrun') = (actual_cost_microusd > hold_cost_microusd
                     OR actual_requests > hold_requests OR actual_steps > hold_steps
                     OR actual_seconds > hold_seconds))
            )""",
            name="ck_budget_reservations_state",
        ),
        CheckConstraint(
            "(started_at IS NULL OR (started_at >= created_at AND started_at < expires_at)) "
            "AND (finished_at IS NULL OR (finished_at >= created_at AND "
            "(started_at IS NULL OR finished_at >= started_at))) "
            "AND (release_reason IS DISTINCT FROM 'lease_expired' OR finished_at >= expires_at)",
            name="ck_budget_reservations_times",
        ),
        Index("ix_budget_reservations_expiry", "tenant_id", "status", "expires_at"),
        Index("ix_budget_reservations_mission", "tenant_id", "mission_id"),
        {"schema": "portfolio"},
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    goal_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    goal_version: Mapped[int] = mapped_column(Integer, nullable=False)
    mission_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    operation_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    action_digest: Mapped[str] = mapped_column(String(71), nullable=False)
    request_digest: Mapped[str] = mapped_column(String(71), nullable=False)
    month_start: Mapped[date] = mapped_column(Date, nullable=False)
    tenant_account_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    goal_account_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    mission_account_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    hold_cost_microusd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    hold_requests: Mapped[int] = mapped_column(BigInteger, nullable=False)
    hold_steps: Mapped[int] = mapped_column(BigInteger, nullable=False)
    hold_seconds: Mapped[int] = mapped_column(BigInteger, nullable=False)
    actual_cost_microusd: Mapped[int | None] = mapped_column(BigInteger)
    actual_requests: Mapped[int | None] = mapped_column(BigInteger)
    actual_steps: Mapped[int | None] = mapped_column(BigInteger)
    actual_seconds: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    claim_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    release_reason: Mapped[str | None] = mapped_column(String(30))
    cost_measured: Mapped[bool | None] = mapped_column(Boolean)
    evidence_digest: Mapped[str | None] = mapped_column(String(71))
