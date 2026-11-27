"""Mission aggregate, immutable versions, ledger events and checkpoints."""

from datetime import datetime
from typing import Any
from uuid import UUID

from aeo_contracts.missions import MissionState
from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

# Import dependency models so standalone metadata includes FK targets.
from aeo_platform import goal_models  # noqa: F401
from aeo_platform.models import Base

STATES_SQL = ", ".join(f"'{state.value}'" for state in MissionState)


def _digest_check(field: str, table: str, *, optional: bool = False) -> CheckConstraint:
    prefix = f"{field} IS NULL OR " if optional else ""
    return CheckConstraint(
        f"{prefix}{field} ~ '^sha256:[0-9a-f]{{64}}$'", name=f"ck_{table}_{field}"
    )


class Mission(Base):
    __tablename__ = "missions"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_missions_tenant_id"),
        ForeignKeyConstraint(
            ["tenant_id", "goal_id"],
            ["planning.goals.tenant_id", "planning.goals.id"],
            name="fk_missions_goal",
        ),
        ForeignKeyConstraint(
            ["goal_id", "goal_version"],
            ["planning.goal_versions.goal_id", "planning.goal_versions.version"],
            name="fk_missions_goal_version",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "asset_id"],
            ["identity.assets.tenant_id", "identity.assets.id"],
            name="fk_missions_asset",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "opportunity_id"],
            ["analysis.opportunities.tenant_id", "analysis.opportunities.id"],
            name="fk_missions_opportunity",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "id", "current_plan_version"],
            [
                "missions.mission_versions.tenant_id",
                "missions.mission_versions.mission_id",
                "missions.mission_versions.version",
            ],
            name="fk_missions_current_version",
            use_alter=True,
            deferrable=True,
            initially="DEFERRED",
        ),
        CheckConstraint(
            "goal_version > 0 AND current_plan_version > 0 AND row_version > 0",
            name="ck_missions_versions",
        ),
        CheckConstraint(f"state IN ({STATES_SQL})", name="ck_missions_state"),
        CheckConstraint(
            """(warrant IS NULL AND warrant_version IS NULL AND policy_version IS NULL AND warrant_digest IS NULL)
            OR (warrant IS NOT NULL AND jsonb_typeof(warrant) = 'object'
                AND warrant_version IS NOT NULL AND warrant_version > 0
                AND policy_version IS NOT NULL AND policy_version > 0 AND warrant_digest IS NOT NULL)""",
            name="ck_missions_warrant",
        ),
        CheckConstraint(
            "state IN ('PROPOSED','ELIGIBILITY_CHECK','REJECTED','NEEDS_EVIDENCE',"
            "'CANCEL_REQUESTED','COMPENSATING','CANCELLED') OR warrant IS NOT NULL",
            name="ck_missions_active_warrant",
        ),
        CheckConstraint(
            "jsonb_typeof(repair_failures) = 'array' AND repair_cycles BETWEEN 0 AND 10 "
            "AND jsonb_array_length(repair_failures) = repair_cycles",
            name="ck_missions_repairs",
        ),
        CheckConstraint(
            "updated_at >= created_at AND (started_at IS NULL OR started_at >= created_at)",
            name="ck_missions_times",
        ),
        CheckConstraint(
            "(started_at IS NULL AND execution_started_sequence IS NULL) OR "
            "(started_at IS NOT NULL AND execution_started_sequence IS NOT NULL "
            "AND execution_started_sequence > 0 AND execution_started_sequence <= row_version)",
            name="ck_missions_execution_sequence",
        ),
        CheckConstraint(
            "verified_artifact_digest IS NULL OR (candidate_artifact_digest IS NOT NULL "
            "AND verified_artifact_digest = candidate_artifact_digest)",
            name="ck_missions_verified_artifact",
        ),
        CheckConstraint(
            "delivered_artifact_digest IS NULL OR (verified_artifact_digest IS NOT NULL "
            "AND delivered_artifact_digest = verified_artifact_digest)",
            name="ck_missions_delivered_artifact",
        ),
        *(
            _digest_check(field, "missions", optional=True)
            for field in (
                "warrant_digest",
                "candidate_artifact_digest",
                "verified_artifact_digest",
                "delivered_artifact_digest",
            )
        ),
        Index("ix_missions_goal_state", "tenant_id", "goal_id", "state"),
        {"schema": "missions"},
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    goal_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    goal_version: Mapped[int] = mapped_column(Integer, nullable=False)
    asset_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    opportunity_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    current_plan_version: Mapped[int] = mapped_column(Integer, nullable=False)
    row_version: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(40), nullable=False)
    warrant: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    warrant_version: Mapped[int | None] = mapped_column(Integer)
    policy_version: Mapped[int | None] = mapped_column(Integer)
    warrant_digest: Mapped[str | None] = mapped_column(String(71))
    repair_cycles: Mapped[int] = mapped_column(Integer, nullable=False)
    repair_failures: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    candidate_artifact_digest: Mapped[str | None] = mapped_column(String(71))
    verified_artifact_digest: Mapped[str | None] = mapped_column(String(71))
    delivered_artifact_digest: Mapped[str | None] = mapped_column(String(71))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    execution_started_sequence: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MissionVersion(Base):
    __tablename__ = "mission_versions"
    __table_args__ = (
        UniqueConstraint("tenant_id", "mission_id", "version", name="uq_mission_versions_tenant"),
        ForeignKeyConstraint(
            ["tenant_id", "mission_id"],
            ["missions.missions.tenant_id", "missions.missions.id"],
            name="fk_mission_versions_mission",
        ),
        CheckConstraint("version > 0", name="ck_mission_versions_positive"),
        CheckConstraint("jsonb_typeof(spec) = 'object'", name="ck_mission_versions_spec"),
        _digest_check("spec_digest", "mission_versions"),
        {"schema": "missions"},
    )

    tenant_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    mission_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    spec: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    spec_digest: Mapped[str] = mapped_column(String(71), nullable=False)
    actor_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    actor_type: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MissionCheckpoint(Base):
    __tablename__ = "checkpoints"
    __table_args__ = (
        UniqueConstraint("tenant_id", "mission_id", "id", name="uq_checkpoints_tenant_mission_id"),
        UniqueConstraint("mission_id", "sequence", name="uq_checkpoints_sequence"),
        ForeignKeyConstraint(
            ["tenant_id", "mission_id", "plan_version"],
            [
                "missions.mission_versions.tenant_id",
                "missions.mission_versions.mission_id",
                "missions.mission_versions.version",
            ],
            name="fk_checkpoints_version",
        ),
        CheckConstraint("sequence > 0", name="ck_checkpoints_sequence"),
        CheckConstraint("jsonb_typeof(checkpoint) = 'object'", name="ck_checkpoints_document"),
        _digest_check("digest", "checkpoints"),
        Index("ix_checkpoints_tenant_mission_sequence", "tenant_id", "mission_id", "sequence"),
        {"schema": "missions"},
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    mission_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    plan_version: Mapped[int] = mapped_column(Integer, nullable=False)
    digest: Mapped[str] = mapped_column(String(71), nullable=False)
    checkpoint: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MissionEvent(Base):
    __tablename__ = "mission_events"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "mission_id", "id", name="uq_mission_events_tenant_mission_id"
        ),
        UniqueConstraint("mission_id", "sequence", name="uq_mission_events_sequence"),
        UniqueConstraint("mission_id", "operation_id", name="uq_mission_events_operation"),
        ForeignKeyConstraint(
            ["tenant_id", "mission_id", "plan_version"],
            [
                "missions.mission_versions.tenant_id",
                "missions.mission_versions.mission_id",
                "missions.mission_versions.version",
            ],
            name="fk_mission_events_version",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "mission_id", "previous_event_id"],
            [
                "missions.mission_events.tenant_id",
                "missions.mission_events.mission_id",
                "missions.mission_events.id",
            ],
            name="fk_mission_events_previous",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "mission_id", "checkpoint_id"],
            [
                "missions.checkpoints.tenant_id",
                "missions.checkpoints.mission_id",
                "missions.checkpoints.id",
            ],
            name="fk_mission_events_checkpoint",
        ),
        CheckConstraint("sequence > 0", name="ck_mission_events_sequence"),
        CheckConstraint(
            "(sequence = 1 AND previous_event_id IS NULL AND previous_state IS NULL) OR "
            "(sequence > 1 AND previous_event_id IS NOT NULL AND previous_state IS NOT NULL)",
            name="ck_mission_events_chain",
        ),
        CheckConstraint(
            f"state IN ({STATES_SQL}) AND (previous_state IS NULL OR previous_state IN ({STATES_SQL}))",
            name="ck_mission_events_state",
        ),
        CheckConstraint(
            "actor_type IN ('human_user','service_worker')", name="ck_mission_events_actor"
        ),
        *(
            _digest_check(field, "mission_events", optional=optional)
            for field, optional in (
                ("input_digest", False),
                ("payload_digest", False),
                ("gate_digest", False),
                ("evidence_digest", False),
                ("artifact_digest", True),
                ("spec_digest", False),
                ("warrant_digest", True),
                ("verification_digest", True),
                ("repair_failure_signature", True),
            )
        ),
        Index("ix_mission_events_tenant_mission_sequence", "tenant_id", "mission_id", "sequence"),
        {"schema": "missions"},
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    mission_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    plan_version: Mapped[int] = mapped_column(Integer, nullable=False)
    operation_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    event_type: Mapped[str] = mapped_column(String(120), nullable=False)
    actor_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    actor_type: Mapped[str] = mapped_column(String(32), nullable=False)
    previous_state: Mapped[str | None] = mapped_column(String(40))
    state: Mapped[str] = mapped_column(String(40), nullable=False)
    reason: Mapped[str] = mapped_column(String(80), nullable=False)
    input_digest: Mapped[str] = mapped_column(String(71), nullable=False)
    payload_digest: Mapped[str] = mapped_column(String(71), nullable=False)
    previous_event_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    gate_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    gate_digest: Mapped[str] = mapped_column(String(71), nullable=False)
    evidence_digest: Mapped[str] = mapped_column(String(71), nullable=False)
    policy_decision_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    spec_digest: Mapped[str] = mapped_column(String(71), nullable=False)
    warrant_digest: Mapped[str | None] = mapped_column(String(71))
    artifact_digest: Mapped[str | None] = mapped_column(String(71))
    verification_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    verification_digest: Mapped[str | None] = mapped_column(String(71))
    repair_failure_signature: Mapped[str | None] = mapped_column(String(71))
    checkpoint_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
