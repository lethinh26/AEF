"""PostgreSQL authority records, registered on the shared platform metadata."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from aeo_platform import budget_models, mission_models  # noqa: F401
from aeo_platform.models import Base


class GlobalAuthority(Base):
    __tablename__ = "global_authority"
    __table_args__ = (
        CheckConstraint("id = 1 AND epoch BETWEEN 1 AND 2147483647", name="ck_global_authority"),
        {"schema": "security"},
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    epoch: Mapped[int] = mapped_column(Integer, nullable=False)


class PlatformAdmin(Base):
    """Explicitly provisioned by the deployment administrator, not a tenant API."""

    __tablename__ = "platform_admins"
    __table_args__ = {"schema": "security"}
    user_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("identity.users.id"), primary_key=True
    )


class AuthorityPolicyVersion(Base):
    __tablename__ = "policy_versions"
    __table_args__ = (
        CheckConstraint("version > 0", name="ck_authority_policy_version"),
        CheckConstraint("jsonb_typeof(policy) = 'object'", name="ck_authority_policy_object"),
        {"schema": "security"},
    )
    tenant_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("identity.organizations.id"), primary_key=True
    )
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    policy: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    digest: Mapped[str] = mapped_column(String(71), nullable=False)
    actor_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class TenantAuthority(Base):
    __tablename__ = "tenant_authority"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "policy_version"],
            ["security.policy_versions.tenant_id", "security.policy_versions.version"],
            name="fk_authority_current_policy",
        ),
        CheckConstraint("epoch BETWEEN 1 AND 2147483647", name="ck_tenant_authority_epoch"),
        {"schema": "security"},
    )
    tenant_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("identity.organizations.id"), primary_key=True
    )
    policy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    epoch: Mapped[int] = mapped_column(Integer, nullable=False)


class AuthorityControl(Base):
    __tablename__ = "authority_controls"
    __table_args__ = (
        CheckConstraint(
            "mode IN ('STOP','FREEZE_WRITE','REVOKE','QUARANTINE')",
            name="ck_authority_control_mode",
        ),
        CheckConstraint(
            "tenant_id IS NOT NULL OR (goal_id IS NULL AND mission_id IS NULL AND asset_id IS NULL AND principal_id IS NULL)",
            name="ck_authority_control_scope",
        ),
        CheckConstraint(
            "(cleared_at IS NULL AND cleared_by IS NULL) OR "
            "(cleared_at IS NOT NULL AND cleared_by IS NOT NULL AND cleared_at >= created_at AND mode <> 'REVOKE')",
            name="ck_authority_control_clear",
        ),
        Index("ix_authority_control_tenant", "tenant_id", "cleared_at"),
        {"schema": "security"},
    )
    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("identity.organizations.id")
    )
    goal_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    mission_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    asset_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    principal_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    mode: Mapped[str] = mapped_column(String(24), nullable=False)
    created_by: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    cleared_by: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    cleared_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AuthorityWarrant(Base):
    __tablename__ = "warrants"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "mission_id"],
            ["missions.missions.tenant_id", "missions.missions.id"],
            name="fk_authority_warrant_mission",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "policy_version"],
            ["security.policy_versions.tenant_id", "security.policy_versions.version"],
            name="fk_authority_warrant_policy",
        ),
        UniqueConstraint("tenant_id", "mission_id", "version", name="uq_authority_warrant_version"),
        CheckConstraint(
            "version > 0 AND policy_version > 0 AND jsonb_typeof(warrant) = 'object'",
            name="ck_authority_warrant",
        ),
        {"schema": "security"},
    )
    mission_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    policy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    principal_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    warrant: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    digest: Mapped[str] = mapped_column(String(71), nullable=False)
    eligibility_decision_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AuthorityDecision(Base):
    __tablename__ = "policy_decisions"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_authority_decision_tenant"),
        CheckConstraint("jsonb_typeof(decision) = 'object'", name="ck_authority_decision_object"),
        Index("ix_authority_decision_operation", "tenant_id", "operation_id", "evaluated_at"),
        {"schema": "security"},
    )
    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("identity.organizations.id"), nullable=False
    )
    operation_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    mission_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    decision: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    binding_digest: Mapped[str | None] = mapped_column(String(71))
    authority_epoch: Mapped[int | None] = mapped_column(BigInteger)
    evaluated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    approval_deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AuthorityApproval(Base):
    __tablename__ = "approvals"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "decision_id"],
            ["security.policy_decisions.tenant_id", "security.policy_decisions.id"],
            name="fk_authority_approval_decision",
        ),
        UniqueConstraint(
            "tenant_id",
            "operation_id",
            "binding_digest",
            "approver_id",
            name="uq_authority_approval_once",
        ),
        CheckConstraint("status IN ('approved','rejected')", name="ck_authority_approval_status"),
        CheckConstraint("expires_at > decided_at", name="ck_authority_approval_expiry"),
        CheckConstraint(
            "(consumed_at IS NULL AND consumed_by IS NULL) OR "
            "(consumed_at IS NOT NULL AND consumed_by IS NOT NULL AND status = 'approved' "
            "AND consumed_at >= decided_at AND consumed_at < expires_at)",
            name="ck_authority_approval_consume",
        ),
        Index("ix_authority_approval_operation", "tenant_id", "operation_id", "binding_digest"),
        {"schema": "security"},
    )
    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    decision_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    operation_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    binding_digest: Mapped[str] = mapped_column(String(71), nullable=False)
    approver_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("identity.users.id"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(12), nullable=False)
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    consumed_by: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))


class AuthorityPermit(Base):
    __tablename__ = "action_permits"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "decision_id"],
            ["security.policy_decisions.tenant_id", "security.policy_decisions.id"],
            name="fk_authority_permit_decision",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "mission_id"],
            ["missions.missions.tenant_id", "missions.missions.id"],
            name="fk_authority_permit_mission",
        ),
        UniqueConstraint("tenant_id", "operation_id", name="uq_authority_permit_operation"),
        UniqueConstraint("budget_reservation_id", name="uq_authority_permit_budget"),
        CheckConstraint(
            "state IN ('issued','claimed','revoked','cancel_requested','settled')",
            name="ck_authority_permit_state",
        ),
        CheckConstraint(
            "(state IN ('issued','revoked') AND claimed_at IS NULL AND settled_at IS NULL) OR "
            "(state IN ('claimed','cancel_requested') AND claimed_at IS NOT NULL AND settled_at IS NULL) OR "
            "(state = 'settled' AND claimed_at IS NOT NULL AND settled_at IS NOT NULL)",
            name="ck_authority_permit_state_times",
        ),
        CheckConstraint(
            "expires_at > issued_at AND (claimed_at IS NULL OR claimed_at < expires_at)",
            name="ck_authority_permit_expiry",
        ),
        CheckConstraint("jsonb_typeof(permit) = 'object'", name="ck_authority_permit_object"),
        Index("ix_authority_permit_tenant_state", "tenant_id", "state"),
        {"schema": "security"},
    )
    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    mission_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    decision_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, unique=True)
    operation_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    budget_reservation_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("portfolio.budget_reservations.id"), nullable=False
    )
    permit: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    digest: Mapped[str] = mapped_column(String(71), nullable=False)
    authority_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False)
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    outcome: Mapped[str | None] = mapped_column(String(32))
    result_digest: Mapped[str | None] = mapped_column(String(71))
