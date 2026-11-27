"""Capability registry persistence (all records append-only)."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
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

from aeo_platform import mission_models  # noqa: F401
from aeo_platform.models import Base

_VERSION = "version ~ '^(0|[1-9][0-9]{0,2})[.](0|[1-9][0-9]{0,2})[.](0|[1-9][0-9]{0,2})$'"
_DIGEST = "digest ~ '^sha256:[0-9a-f]{64}$'"
_KEY = ["tenant_id", "capability_id", "version"]
_REF = [
    "knowledge.capability_versions.tenant_id",
    "knowledge.capability_versions.capability_id",
    "knowledge.capability_versions.version",
]


class CapabilityFamilyRow(Base):
    __tablename__ = "capability_families"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "goal_id"],
            ["planning.goals.tenant_id", "planning.goals.id"],
            name="fk_capability_goal",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "asset_id"],
            ["identity.assets.tenant_id", "identity.assets.id"],
            name="fk_capability_asset",
        ),
        {"schema": "knowledge"},
    )
    tenant_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    capability_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    goal_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    asset_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    owner_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("identity.users.id"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class CapabilityVersionRow(Base):
    __tablename__ = "capability_versions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "capability_id"],
            [
                "knowledge.capability_families.tenant_id",
                "knowledge.capability_families.capability_id",
            ],
            name="fk_capability_version_family",
        ),
        CheckConstraint(
            f"{_VERSION} AND jsonb_typeof(manifest) = 'object' AND {_DIGEST}",
            name="ck_capability_version_document",
        ),
        {"schema": "knowledge"},
    )
    tenant_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    capability_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    version: Mapped[str] = mapped_column(String(32), primary_key=True)
    manifest: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    digest: Mapped[str] = mapped_column(String(71), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class CapabilityExperimentRow(Base):
    __tablename__ = "capability_experiments"
    __table_args__ = (
        ForeignKeyConstraint(_KEY, _REF, name="fk_capability_experiment_version"),
        UniqueConstraint("id"),
        CheckConstraint(
            f"suite IN ('heldout', 'monitor') AND jsonb_typeof(report) = 'object' AND {_DIGEST}",
            name="ck_capability_experiment_document",
        ),
        {"schema": "quality"},
    )
    tenant_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    capability_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    version: Mapped[str] = mapped_column(String(32), primary_key=True)
    suite: Mapped[str] = mapped_column(String(16), primary_key=True)
    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    report: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    digest: Mapped[str] = mapped_column(String(71), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class CapabilityEventRow(Base):
    __tablename__ = "capability_events"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "capability_id", "operation_id", name="uq_capability_event_operation"
        ),
        ForeignKeyConstraint(_KEY, _REF, name="fk_capability_event_version"),
        ForeignKeyConstraint(
            ["tenant_id", "capability_id", "active_version"],
            _REF,
            name="fk_capability_event_active",
        ),
        CheckConstraint(
            f"revision > 0 AND state IN ('CANDIDATE', 'LAB_EVALUATED', 'PILOT', 'QUARANTINED', 'DEPRECATED', 'RETIRED') AND jsonb_typeof(event) = 'object' AND {_DIGEST}",
            name="ck_capability_event_document",
        ),
        {"schema": "knowledge"},
    )
    tenant_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    capability_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    operation_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    version: Mapped[str] = mapped_column(String(32), nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False)
    active_version: Mapped[str | None] = mapped_column(String(32))
    event: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    digest: Mapped[str] = mapped_column(String(71), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class CapabilityPlanPinRow(Base):
    __tablename__ = "capability_plan_pins"
    __table_args__ = (
        ForeignKeyConstraint(_KEY, _REF, name="fk_capability_pin_version"),
        ForeignKeyConstraint(
            ["tenant_id", "mission_id", "plan_version"],
            [
                "missions.mission_versions.tenant_id",
                "missions.mission_versions.mission_id",
                "missions.mission_versions.version",
            ],
            name="fk_capability_pin_mission",
        ),
        CheckConstraint(
            f"plan_version > 0 AND jsonb_typeof(pin) = 'object' AND {_DIGEST} AND (pin->>'purpose') IS NOT DISTINCT FROM 'lab_only'",
            name="ck_capability_pin_document",
        ),
        {"schema": "knowledge"},
    )
    tenant_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    capability_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    mission_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    plan_version: Mapped[int] = mapped_column(Integer, primary_key=True)
    version: Mapped[str] = mapped_column(String(32), nullable=False)
    pin: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    digest: Mapped[str] = mapped_column(String(71), nullable=False)
    pinned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
