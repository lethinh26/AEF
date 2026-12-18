"""Track in-flight artifact uploads for safe orphan cleanup.

Revision ID: 0006_artifact_uploads
Revises: 0005_source_retry_deadline
Create Date: 2026-11-22
"""

from alembic import op

revision = "0006_artifact_uploads"
down_revision = "0005_source_retry_deadline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE infra.artifact_upload_reservations (
            storage_key VARCHAR(1024) PRIMARY KEY,
            expires_at TIMESTAMPTZ NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_artifact_upload_reservations_expires_at "
        "ON infra.artifact_upload_reservations(expires_at)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS infra.artifact_upload_reservations")
