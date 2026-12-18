"""Goal persistence models sharing the canonical platform metadata."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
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

from aeo_platform.models import JSON_DOCUMENT, Base


class GoalVersion(Base):
    __tablename__ = "goal_versions"
    __table_args__ = (
        CheckConstraint("version > 0", name="goal_versions_version_check"),
        ForeignKeyConstraint(
            ["tenant_id", "goal_id"],
            ["planning.goals.tenant_id", "planning.goals.id"],
            ondelete="CASCADE",
        ),
        {"schema": "planning"},
    )

    tenant_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    goal_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    spec: Mapped[dict[str, Any]] = mapped_column(JSON_DOCUMENT, nullable=False)
    created_by: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("identity.users.id"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class GoalMeasurement(Base):
    __tablename__ = "goal_measurements"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "goal_id"],
            ["planning.goals.tenant_id", "planning.goals.id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["goal_id", "goal_version"],
            ["planning.goal_versions.goal_id", "planning.goal_versions.version"],
            name="fk_goal_measurements_version",
        ),
        UniqueConstraint(
            "tenant_id",
            "goal_id",
            "goal_version",
            "metric_key",
            "measured_at",
            name="uq_goal_measurement_version_time",
        ),
        Index("ix_goal_measurements_goal_time", "tenant_id", "goal_id", text("measured_at DESC")),
        Index(
            "ix_goal_measurements_current",
            "tenant_id",
            "goal_id",
            "goal_version",
            "metric_key",
            text("measured_at DESC"),
        ),
        {"schema": "planning"},
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("identity.organizations.id"), nullable=False
    )
    goal_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    goal_version: Mapped[int | None] = mapped_column(Integer)
    metric_key: Mapped[str] = mapped_column(String(120), nullable=False)
    observed_value: Mapped[dict[str, Any]] = mapped_column(JSON_DOCUMENT, nullable=False)
    measured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source_ref: Mapped[str | None] = mapped_column(String(1024))
