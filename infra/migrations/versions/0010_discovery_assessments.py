"""Persist structured discovery assessments and opportunity versions."""

from alembic import op

revision = "0010_discovery_assessments"
down_revision = "0009_budget_ledger"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE analysis.findings ADD COLUMN assessment JSONB")
    op.execute("ALTER TABLE analysis.opportunities ADD COLUMN assessment JSONB")
    op.execute(
        "ALTER TABLE analysis.opportunities ADD COLUMN row_version INTEGER NOT NULL DEFAULT 1"
    )
    op.execute(
        "ALTER TABLE analysis.opportunities ADD CONSTRAINT ck_opportunities_row_version_positive CHECK (row_version > 0)"
    )
    op.execute("""
        UPDATE analysis.opportunities AS opportunity SET row_version = event.version
        FROM (
            SELECT tenant_id, aggregate_id, max(aggregate_version) AS version
            FROM infra.outbox_events WHERE aggregate_type = 'opportunity'
            GROUP BY tenant_id, aggregate_id
        ) AS event
        WHERE opportunity.tenant_id = event.tenant_id AND opportunity.id = event.aggregate_id
          AND event.version > opportunity.row_version
    """)


def downgrade() -> None:
    op.execute(
        "ALTER TABLE analysis.opportunities DROP CONSTRAINT ck_opportunities_row_version_positive"
    )
    op.execute("ALTER TABLE analysis.opportunities DROP COLUMN row_version")
    op.execute("ALTER TABLE analysis.opportunities DROP COLUMN assessment")
    op.execute("ALTER TABLE analysis.findings DROP COLUMN assessment")
