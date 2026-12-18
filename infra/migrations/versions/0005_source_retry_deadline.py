"""Persist upstream retry deadlines for GitHub source synchronization.

Revision ID: 0005_source_retry_deadline
Revises: 0004_idempotency_keys
Create Date: 2026-11-22
"""

from alembic import op

revision = "0005_source_retry_deadline"
down_revision = "0004_idempotency_keys"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE world.source_connections ADD COLUMN retry_after_at TIMESTAMPTZ")
    op.execute(
        "CREATE INDEX ix_source_connections_retry_after "
        "ON world.source_connections(retry_after_at) WHERE retry_after_at IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS world.ix_source_connections_retry_after")
    op.execute("ALTER TABLE world.source_connections DROP COLUMN IF EXISTS retry_after_at")
