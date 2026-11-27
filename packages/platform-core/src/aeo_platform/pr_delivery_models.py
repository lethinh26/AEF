"""Storage mapping for durable PR delivery intents."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from aeo_platform import authority_models  # noqa: F401
from aeo_platform.models import Base


class PRDeliveryIntent(Base):
    __tablename__ = "pr_delivery_intents"
    __table_args__ = (
        UniqueConstraint("tenant_id", "mission_id", name="uq_pr_delivery_mission"),
        ForeignKeyConstraint(
            ["tenant_id", "mission_id", "plan_version"],
            [
                "missions.mission_versions.tenant_id",
                "missions.mission_versions.mission_id",
                "missions.mission_versions.version",
            ],
            name="fk_pr_delivery_plan",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "operation_id"],
            ["security.action_permits.tenant_id", "security.action_permits.operation_id"],
            name="fk_pr_delivery_operation",
        ),
        {"schema": "missions"},
    )
    operation_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    mission_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    plan_version: Mapped[int] = mapped_column(Integer, nullable=False)
    principal_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    permit_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("security.action_permits.id"), nullable=False, unique=True
    )
    request_digest: Mapped[str] = mapped_column(String(71), nullable=False)
    pin_digest: Mapped[str] = mapped_column(String(71), nullable=False)
    pins: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    remote_number: Mapped[int | None] = mapped_column(BigInteger)
    evidence_digest: Mapped[str | None] = mapped_column(String(71))
