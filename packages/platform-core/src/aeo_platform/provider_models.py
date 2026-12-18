"""Versioned provider control-plane records; no credential values."""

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
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from aeo_platform import authority_models  # noqa: F401
from aeo_platform.models import Base


class ProviderProfileVersion(Base):
    __tablename__ = "provider_profile_versions"
    __table_args__ = (
        CheckConstraint(
            "version > 0 AND jsonb_typeof(profile) = 'object'", name="ck_provider_profile_version"
        ),
        {"schema": "security"},
    )
    tenant_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("identity.organizations.id"), primary_key=True
    )
    provider_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    profile: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    digest: Mapped[str] = mapped_column(String(71), nullable=False)
    actor_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ProviderCurrent(Base):
    __tablename__ = "provider_current"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "provider_id", "version"],
            [
                "security.provider_profile_versions.tenant_id",
                "security.provider_profile_versions.provider_id",
                "security.provider_profile_versions.version",
            ],
            name="fk_provider_current_version",
        ),
        {"schema": "security"},
    )
    tenant_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    provider_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    revoked: Mapped[bool] = mapped_column(Boolean, nullable=False)


class ProviderProbeAttempt(Base):
    __tablename__ = "provider_probe_attempts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "provider_id", "profile_version"],
            [
                "security.provider_profile_versions.tenant_id",
                "security.provider_profile_versions.provider_id",
                "security.provider_profile_versions.version",
            ],
            name="fk_provider_probe_profile",
        ),
        UniqueConstraint("tenant_id", "operation_id", name="uq_provider_probe_operation"),
        CheckConstraint(
            "(completed_at IS NULL AND result IS NULL) OR (completed_at IS NOT NULL AND result IS NOT NULL AND jsonb_typeof(result) = 'object')",
            name="ck_provider_probe_result",
        ),
        Index("ix_provider_probe_time", "tenant_id", "started_at"),
        {"schema": "security"},
    )
    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    provider_id: Mapped[str] = mapped_column(String(80), nullable=False)
    profile_version: Mapped[int] = mapped_column(Integer, nullable=False)
    operation_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    actor_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))


class ProviderGrantRecord(Base):
    __tablename__ = "provider_grants"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "provider_id", "profile_version"],
            [
                "security.provider_profile_versions.tenant_id",
                "security.provider_profile_versions.provider_id",
                "security.provider_profile_versions.version",
            ],
            name="fk_provider_grant_profile",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "mission_id"],
            ["missions.missions.tenant_id", "missions.missions.id"],
            name="fk_provider_grant_mission",
        ),
        UniqueConstraint(
            "tenant_id",
            "mission_id",
            "provider_id",
            "profile_version",
            "authority_epoch",
            name="uq_provider_grant_binding",
        ),
        CheckConstraint(
            "authority_epoch > 0 AND jsonb_typeof(\"grant\") = 'object'",
            name="ck_provider_grant_binding",
        ),
        {"schema": "security"},
    )
    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    mission_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    provider_id: Mapped[str] = mapped_column(String(80), nullable=False)
    profile_version: Mapped[int] = mapped_column(Integer, nullable=False)
    authority_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    grant: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    digest: Mapped[str] = mapped_column(String(71), nullable=False)
    actor_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
