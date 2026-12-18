"""Immutable CI outcome baseline and inconclusive outcome evidence registry."""

from alembic import op

revision = "0015_outcome_registry"
down_revision = "0014_provider_registry"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE missions.outcome_baselines (
            tenant_id UUID NOT NULL,
            mission_id UUID NOT NULL,
            plan_version INTEGER NOT NULL,
            pinned_at TIMESTAMPTZ NOT NULL,
            baseline JSONB NOT NULL,
            digest VARCHAR(71) NOT NULL,
            PRIMARY KEY (tenant_id, mission_id, plan_version),
            CONSTRAINT fk_outcome_baseline_plan FOREIGN KEY (tenant_id, mission_id, plan_version)
                REFERENCES missions.mission_versions(tenant_id, mission_id, version),
            CONSTRAINT ck_outcome_baseline_document CHECK (
                plan_version > 0 AND jsonb_typeof(baseline) = 'object'
                AND digest ~ '^sha256:[0-9a-f]{64}$'
            )
        )
    """)
    op.execute("""
        CREATE TABLE missions.outcome_reports (
            tenant_id UUID NOT NULL,
            mission_id UUID NOT NULL,
            plan_version INTEGER NOT NULL,
            delivery_event_id UUID NOT NULL,
            recorded_at TIMESTAMPTZ NOT NULL,
            report JSONB NOT NULL,
            digest VARCHAR(71) NOT NULL,
            PRIMARY KEY (tenant_id, mission_id, plan_version),
            CONSTRAINT fk_outcome_report_baseline FOREIGN KEY (tenant_id, mission_id, plan_version)
                REFERENCES missions.outcome_baselines(tenant_id, mission_id, plan_version),
            CONSTRAINT fk_outcome_report_delivery FOREIGN KEY (tenant_id, mission_id, delivery_event_id)
                REFERENCES missions.mission_events(tenant_id, mission_id, id),
            CONSTRAINT ck_outcome_report_document CHECK (
                jsonb_typeof(report) = 'object' AND digest ~ '^sha256:[0-9a-f]{64}$'
                AND (report->>'status') IS NOT DISTINCT FROM 'OUTCOME_INCONCLUSIVE'
            )
        )
    """)
    for table in ("outcome_baselines", "outcome_reports"):
        op.execute(
            f"CREATE TRIGGER outcome_history_immutable BEFORE UPDATE ON missions.{table} "
            "FOR EACH ROW EXECUTE FUNCTION security.reject_authority_history_update()"
        )


def downgrade() -> None:
    op.execute("DROP TABLE missions.outcome_reports")
    op.execute("DROP TABLE missions.outcome_baselines")
