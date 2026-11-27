"""Durable scheduler decisions, capacity leases and human attention queue."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from aeo_platform import authority_models  # noqa: F401
from aeo_platform.models import Base


class SchedulerConfigVersion(Base):
    __tablename__ = "scheduler_configs"
    __table_args__ = (
        CheckConstraint(
            "version > 0 AND jsonb_typeof(config) = 'object'", name="ck_scheduler_config"
        ),
        {"schema": "portfolio"},
    )
    tenant_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("identity.organizations.id"), primary_key=True
    )
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    digest: Mapped[str] = mapped_column(String(71), nullable=False)
    actor_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MissionPriorityVersion(Base):
    __tablename__ = "mission_priorities"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "mission_id"],
            ["missions.missions.tenant_id", "missions.missions.id"],
            name="fk_mission_priority_mission",
        ),
        CheckConstraint(
            "version > 0 AND jsonb_typeof(priority) = 'object'", name="ck_mission_priority"
        ),
        Index("ix_mission_priorities_tenant_mission", "tenant_id", "mission_id", "version"),
        {"schema": "portfolio"},
    )
    mission_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    priority: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    digest: Mapped[str] = mapped_column(String(71), nullable=False)
    actor_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class DecisionRecord(Base):
    __tablename__ = "decision_records"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_portfolio_decision_tenant"),
        UniqueConstraint("tenant_id", "operation_id", name="uq_portfolio_decision_operation"),
        ForeignKeyConstraint(
            ["tenant_id", "supersedes"],
            ["portfolio.decision_records.tenant_id", "portfolio.decision_records.id"],
            name="fk_portfolio_decision_previous",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "config_version"],
            ["portfolio.scheduler_configs.tenant_id", "portfolio.scheduler_configs.version"],
            name="fk_portfolio_decision_config",
        ),
        CheckConstraint("jsonb_typeof(decision) = 'object'", name="ck_portfolio_decision_object"),
        Index("ix_portfolio_decision_time", "tenant_id", "decided_at"),
        {"schema": "portfolio"},
    )
    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("identity.organizations.id"), nullable=False
    )
    operation_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    config_version: Mapped[int | None] = mapped_column(Integer)
    supersedes: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    decision: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    digest: Mapped[str] = mapped_column(String(71), nullable=False)
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ResourceLeaseRow(Base):
    __tablename__ = "resource_leases"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_resource_lease_tenant"),
        UniqueConstraint("tenant_id", "mission_id", name="uq_resource_lease_mission"),
        UniqueConstraint("fence", name="uq_resource_lease_fence"),
        ForeignKeyConstraint(
            ["tenant_id", "mission_id"],
            ["missions.missions.tenant_id", "missions.missions.id"],
            name="fk_resource_lease_mission",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "goal_id"],
            ["planning.goals.tenant_id", "planning.goals.id"],
            name="fk_resource_lease_goal",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "asset_id"],
            ["identity.assets.tenant_id", "identity.assets.id"],
            name="fk_resource_lease_asset",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "decision_id"],
            ["portfolio.decision_records.tenant_id", "portfolio.decision_records.id"],
            name="fk_resource_lease_decision",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "config_version"],
            ["portfolio.scheduler_configs.tenant_id", "portfolio.scheduler_configs.version"],
            name="fk_resource_lease_config",
        ),
        CheckConstraint(
            "fence > 0 AND row_version > 0 AND plan_version > 0 AND authority_epoch > 0",
            name="ck_resource_lease_versions",
        ),
        CheckConstraint(
            "state IN ('allocated','active','reconciliation_required','released')",
            name="ck_resource_lease_state",
        ),
        CheckConstraint("access IN ('read','write')", name="ck_resource_lease_access"),
        CheckConstraint(
            "principal_type IN ('agent_run','service_worker')", name="ck_resource_lease_principal"
        ),
        CheckConstraint(
            "expires_at > created_at AND hard_deadline >= expires_at "
            "AND (claimed_at IS NULL OR (claimed_at >= created_at AND claimed_at < hard_deadline))",
            name="ck_resource_lease_times",
        ),
        CheckConstraint(
            "(state = 'allocated' AND claimed_at IS NULL AND released_at IS NULL AND reconciliation_digest IS NULL) OR "
            "(state = 'active' AND claimed_at IS NOT NULL AND released_at IS NULL AND reconciliation_digest IS NULL) OR "
            "(state = 'reconciliation_required' AND released_at IS NULL AND reconciliation_digest IS NULL) OR "
            "(state = 'released' AND released_at IS NOT NULL AND reconciliation_digest IS NOT NULL AND released_at >= created_at)",
            name="ck_resource_lease_state_times",
        ),
        Index("ix_resource_lease_occupancy", "tenant_id", "state", "asset_id", "goal_id"),
        Index(
            "ix_resource_lease_expiry",
            "tenant_id",
            "expires_at",
            postgresql_where=text("state IN ('allocated','active')"),
        ),
        {"schema": "portfolio"},
    )
    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    mission_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    goal_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    asset_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    opportunity_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    decision_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    config_version: Mapped[int] = mapped_column(Integer, nullable=False)
    principal_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    principal_type: Mapped[str] = mapped_column(String(24), nullable=False)
    fence: Mapped[int] = mapped_column(BigInteger, Identity(), nullable=False)
    row_version: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    access: Mapped[str] = mapped_column(String(8), nullable=False)
    emergency: Mapped[bool] = mapped_column(Boolean, nullable=False)
    sandbox: Mapped[bool] = mapped_column(Boolean, nullable=False)
    ci: Mapped[bool] = mapped_column(Boolean, nullable=False)
    authority_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    plan_version: Mapped[int] = mapped_column(Integer, nullable=False)
    warrant_digest: Mapped[str] = mapped_column(String(71), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    hard_deadline: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reconciliation_digest: Mapped[str | None] = mapped_column(String(71))


class ResourceLeaseEvent(Base):
    __tablename__ = "resource_lease_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "lease_id"],
            ["portfolio.resource_leases.tenant_id", "portfolio.resource_leases.id"],
            name="fk_resource_lease_event",
        ),
        UniqueConstraint("lease_id", "sequence", name="uq_resource_lease_event_seq"),
        CheckConstraint(
            "sequence > 0 AND jsonb_typeof(payload) = 'object'", name="ck_resource_lease_event"
        ),
        {"schema": "portfolio"},
    )
    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    lease_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(String(80), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    digest: Mapped[str] = mapped_column(String(71), nullable=False)
    actor_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AttentionQueueRow(Base):
    __tablename__ = "attention_queue"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "mission_id"],
            ["missions.missions.tenant_id", "missions.missions.id"],
            name="fk_attention_mission",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "decision_id"],
            ["portfolio.decision_records.tenant_id", "portfolio.decision_records.id"],
            name="fk_attention_decision",
            deferrable=True,
            initially="DEFERRED",
        ),
        CheckConstraint(
            "occurrences > 0 AND last_seen_at >= first_seen_at AND review_by >= first_seen_at",
            name="ck_attention_times",
        ),
        CheckConstraint(
            "(resolved_at IS NULL AND resolved_by IS NULL) OR "
            "(resolved_at IS NOT NULL AND resolved_by IS NOT NULL AND resolved_at >= first_seen_at)",
            name="ck_attention_resolution",
        ),
        Index(
            "uq_attention_pending",
            "tenant_id",
            "mission_id",
            "reason",
            unique=True,
            postgresql_where=text("resolved_at IS NULL"),
        ),
        Index("ix_attention_owner", "tenant_id", "owner_id", "resolved_at", "review_by"),
        {"schema": "portfolio"},
    )
    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    mission_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    owner_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    decision_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    reason: Mapped[str] = mapped_column(String(40), nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    review_by: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    occurrences: Mapped[int] = mapped_column(Integer, nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_by: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
