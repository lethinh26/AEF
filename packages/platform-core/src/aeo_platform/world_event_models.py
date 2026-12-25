"""Persistence for signed world events (separate from poll completeness)."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from aeo_platform.models import Base

_SOURCE_KEY = ["tenant_id", "source_id"]
_SOURCE_REF = ["world.signed_event_sources.tenant_id", "world.signed_event_sources.source_id"]
_DIGEST = "digest ~ '^sha256:[0-9a-f]{64}$'"


class SignedEventSourceRow(Base):
    __tablename__ = "signed_event_sources"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "source_id", "asset_id"],
            [
                "world.source_connections.tenant_id",
                "world.source_connections.id",
                "world.source_connections.asset_id",
            ],
            name="fk_signed_source_connection",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "asset_id"],
            ["identity.assets.tenant_id", "identity.assets.id"],
            name="fk_signed_source_asset",
        ),
        CheckConstraint(
            f"kind IN ('github_workflow_run', 'dependency_assertion') AND jsonb_typeof(binding) = 'object' AND {_DIGEST}",
            name="ck_signed_source_document",
        ),
        {"schema": "world"},
    )
    tenant_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    source_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    asset_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    binding: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    digest: Mapped[str] = mapped_column(String(71), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class SignedEventRow(Base):
    __tablename__ = "signed_events"
    __table_args__ = (
        ForeignKeyConstraint(_SOURCE_KEY, _SOURCE_REF, name="fk_signed_event_source"),
        UniqueConstraint(
            "tenant_id",
            "source_id",
            "entity_key",
            "entity_version",
            "occurred_at",
            "digest",
            name="uq_signed_event_logical",
        ),
        CheckConstraint(
            f"entity_version > 0 AND jsonb_typeof(payload) = 'object' AND {_DIGEST}",
            name="ck_signed_event_document",
        ),
        Index(
            "ix_signed_event_head",
            "tenant_id",
            "source_id",
            "entity_key",
            text("entity_version DESC"),
            text("occurred_at DESC"),
        ),
        {"schema": "world"},
    )
    tenant_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    source_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    entity_key: Mapped[str] = mapped_column(String(80), nullable=False)
    entity_version: Mapped[int] = mapped_column(BigInteger, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    digest: Mapped[str] = mapped_column(String(71), nullable=False)


class SignedDeliveryRow(Base):
    __tablename__ = "signed_event_deliveries"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "source_id", "event_id"],
            [
                "world.signed_events.tenant_id",
                "world.signed_events.source_id",
                "world.signed_events.id",
            ],
            name="fk_signed_delivery_event",
        ),
        CheckConstraint("body_digest ~ '^sha256:[0-9a-f]{64}$'", name="ck_signed_delivery_digest"),
        Index("ix_signed_delivery_event", "tenant_id", "source_id", "event_id"),
        {"schema": "world"},
    )
    tenant_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    source_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    delivery_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    event_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    body_digest: Mapped[str] = mapped_column(String(71), nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class SignedEventCursorRow(Base):
    __tablename__ = "signed_event_cursors"
    __table_args__ = (
        ForeignKeyConstraint(_SOURCE_KEY, _SOURCE_REF, name="fk_signed_cursor_source"),
        ForeignKeyConstraint(
            ["tenant_id", "source_id", "last_delivery_id"],
            [
                "world.signed_event_deliveries.tenant_id",
                "world.signed_event_deliveries.source_id",
                "world.signed_event_deliveries.delivery_id",
            ],
            name="fk_signed_cursor_delivery",
        ),
        CheckConstraint(
            "event_count > 0 AND delivery_count >= event_count", name="ck_signed_cursor_counts"
        ),
        {"schema": "world"},
    )
    tenant_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    source_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    event_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    delivery_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    max_event_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_delivery_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
