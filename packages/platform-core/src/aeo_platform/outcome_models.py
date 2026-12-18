"""Durable append-only outcome evidence, tied to immutable mission plans."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKeyConstraint, Integer, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from aeo_platform import mission_models  # noqa: F401
from aeo_platform.models import Base


class OutcomeBaselineRow(Base):
    __tablename__ = "outcome_baselines"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "mission_id", "plan_version"],
            [
                "missions.mission_versions.tenant_id",
                "missions.mission_versions.mission_id",
                "missions.mission_versions.version",
            ],
            name="fk_outcome_baseline_plan",
        ),
        CheckConstraint(
            "plan_version > 0 AND jsonb_typeof(baseline) = 'object' AND digest ~ '^sha256:[0-9a-f]{64}$'",
            name="ck_outcome_baseline_document",
        ),
        {"schema": "missions"},
    )
    tenant_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    mission_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    plan_version: Mapped[int] = mapped_column(Integer, primary_key=True)
    pinned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    baseline: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    digest: Mapped[str] = mapped_column(String(71), nullable=False)


class OutcomeReportRow(Base):
    __tablename__ = "outcome_reports"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "mission_id", "plan_version"],
            [
                "missions.outcome_baselines.tenant_id",
                "missions.outcome_baselines.mission_id",
                "missions.outcome_baselines.plan_version",
            ],
            name="fk_outcome_report_baseline",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "mission_id", "delivery_event_id"],
            [
                "missions.mission_events.tenant_id",
                "missions.mission_events.mission_id",
                "missions.mission_events.id",
            ],
            name="fk_outcome_report_delivery",
        ),
        CheckConstraint(
            "jsonb_typeof(report) = 'object' AND digest ~ '^sha256:[0-9a-f]{64}$' "
            "AND (report->>'status') IS NOT DISTINCT FROM 'OUTCOME_INCONCLUSIVE'",
            name="ck_outcome_report_document",
        ),
        {"schema": "missions"},
    )
    tenant_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    mission_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    plan_version: Mapped[int] = mapped_column(Integer, primary_key=True)
    delivery_event_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    report: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    digest: Mapped[str] = mapped_column(String(71), nullable=False)
