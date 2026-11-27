"""Versioned goal health, review and concurrency state.

Revision ID: 0007_goal_os
Revises: 0006_artifact_uploads
"""

from alembic import op

revision = "0007_goal_os"
down_revision = "0006_artifact_uploads"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE planning.goals
            ADD COLUMN row_version INTEGER NOT NULL DEFAULT 1,
            ADD COLUMN last_reviewed_at TIMESTAMPTZ,
            ADD CONSTRAINT ck_goals_row_version_positive CHECK (row_version > 0)
        """
    )
    # Existing observations lack a known charter version. Keep them for
    # history, but never treat them as current evidence by backfilling a guess.
    op.execute(
        """
        ALTER TABLE planning.goal_measurements
            ADD COLUMN goal_version INTEGER,
            ADD CONSTRAINT fk_goal_measurements_version
                FOREIGN KEY (goal_id, goal_version)
                REFERENCES planning.goal_versions(goal_id, version),
            ADD CONSTRAINT uq_goal_measurement_version_time
                UNIQUE (tenant_id, goal_id, goal_version, metric_key, measured_at)
        """
    )
    op.execute(
        """
        CREATE INDEX ix_goal_measurements_current
            ON planning.goal_measurements
                (tenant_id, goal_id, goal_version, metric_key, measured_at DESC)
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX planning.ix_goal_measurements_current")
    op.execute(
        """
        ALTER TABLE planning.goal_measurements
            DROP CONSTRAINT uq_goal_measurement_version_time,
            DROP CONSTRAINT fk_goal_measurements_version,
            DROP COLUMN goal_version
        """
    )
    op.execute(
        """
        ALTER TABLE planning.goals
            DROP CONSTRAINT ck_goals_row_version_positive,
            DROP COLUMN last_reviewed_at,
            DROP COLUMN row_version
        """
    )
