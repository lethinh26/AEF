"""Owner-scoped capability versions, protected lab receipts and lifecycle pins."""

from alembic import op

revision = "0016_capability_registry"
down_revision = "0015_outcome_registry"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE knowledge.capability_families (
            tenant_id UUID NOT NULL,
            capability_id VARCHAR(80) NOT NULL,
            goal_id UUID NOT NULL,
            asset_id UUID NOT NULL,
            owner_id UUID NOT NULL REFERENCES identity.users(id),
            created_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (tenant_id, capability_id),
            CONSTRAINT fk_capability_goal FOREIGN KEY (tenant_id, goal_id)
                REFERENCES planning.goals(tenant_id, id),
            CONSTRAINT fk_capability_asset FOREIGN KEY (tenant_id, asset_id)
                REFERENCES identity.assets(tenant_id, id)
        )
    """)
    op.execute("""
        CREATE TABLE knowledge.capability_versions (
            tenant_id UUID NOT NULL,
            capability_id VARCHAR(80) NOT NULL,
            version VARCHAR(32) NOT NULL,
            manifest JSONB NOT NULL,
            digest VARCHAR(71) NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (tenant_id, capability_id, version),
            CONSTRAINT fk_capability_version_family FOREIGN KEY (tenant_id, capability_id)
                REFERENCES knowledge.capability_families(tenant_id, capability_id),
            CONSTRAINT ck_capability_version_document CHECK (
                version ~ '^(0|[1-9][0-9]{0,2})[.](0|[1-9][0-9]{0,2})[.](0|[1-9][0-9]{0,2})$'
                AND jsonb_typeof(manifest) = 'object' AND digest ~ '^sha256:[0-9a-f]{64}$'
            )
        )
    """)
    op.execute("""
        CREATE TABLE quality.capability_experiments (
            tenant_id UUID NOT NULL,
            capability_id VARCHAR(80) NOT NULL,
            version VARCHAR(32) NOT NULL,
            suite VARCHAR(16) NOT NULL,
            id UUID NOT NULL UNIQUE,
            report JSONB NOT NULL,
            digest VARCHAR(71) NOT NULL,
            recorded_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (tenant_id, capability_id, version, suite),
            CONSTRAINT fk_capability_experiment_version FOREIGN KEY (tenant_id, capability_id, version)
                REFERENCES knowledge.capability_versions(tenant_id, capability_id, version),
            CONSTRAINT ck_capability_experiment_document CHECK (
                suite IN ('heldout', 'monitor') AND jsonb_typeof(report) = 'object'
                AND digest ~ '^sha256:[0-9a-f]{64}$'
            )
        )
    """)
    op.execute("""
        CREATE TABLE knowledge.capability_events (
            tenant_id UUID NOT NULL,
            capability_id VARCHAR(80) NOT NULL,
            revision INTEGER NOT NULL,
            operation_id UUID NOT NULL,
            version VARCHAR(32) NOT NULL,
            state VARCHAR(24) NOT NULL,
            active_version VARCHAR(32),
            event JSONB NOT NULL,
            digest VARCHAR(71) NOT NULL,
            recorded_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (tenant_id, capability_id, revision),
            CONSTRAINT uq_capability_event_operation UNIQUE (tenant_id, capability_id, operation_id),
            CONSTRAINT fk_capability_event_version FOREIGN KEY (tenant_id, capability_id, version)
                REFERENCES knowledge.capability_versions(tenant_id, capability_id, version),
            CONSTRAINT fk_capability_event_active FOREIGN KEY (tenant_id, capability_id, active_version)
                REFERENCES knowledge.capability_versions(tenant_id, capability_id, version),
            CONSTRAINT ck_capability_event_document CHECK (
                revision > 0 AND state IN ('CANDIDATE', 'LAB_EVALUATED', 'PILOT', 'QUARANTINED', 'DEPRECATED', 'RETIRED')
                AND jsonb_typeof(event) = 'object' AND digest ~ '^sha256:[0-9a-f]{64}$'
            )
        )
    """)
    op.execute("""
        CREATE TABLE knowledge.capability_plan_pins (
            tenant_id UUID NOT NULL,
            capability_id VARCHAR(80) NOT NULL,
            mission_id UUID NOT NULL,
            plan_version INTEGER NOT NULL,
            version VARCHAR(32) NOT NULL,
            pin JSONB NOT NULL,
            digest VARCHAR(71) NOT NULL,
            pinned_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (tenant_id, capability_id, mission_id, plan_version),
            CONSTRAINT fk_capability_pin_version FOREIGN KEY (tenant_id, capability_id, version)
                REFERENCES knowledge.capability_versions(tenant_id, capability_id, version),
            CONSTRAINT fk_capability_pin_mission FOREIGN KEY (tenant_id, mission_id, plan_version)
                REFERENCES missions.mission_versions(tenant_id, mission_id, version),
            CONSTRAINT ck_capability_pin_document CHECK (
                plan_version > 0 AND jsonb_typeof(pin) = 'object' AND digest ~ '^sha256:[0-9a-f]{64}$'
                AND (pin->>'purpose') IS NOT DISTINCT FROM 'lab_only'
            )
        )
    """)
    for schema, table in (
        ("knowledge", "capability_families"),
        ("knowledge", "capability_versions"),
        ("quality", "capability_experiments"),
        ("knowledge", "capability_events"),
        ("knowledge", "capability_plan_pins"),
    ):
        op.execute(
            f"CREATE TRIGGER capability_history_immutable BEFORE UPDATE ON {schema}.{table} "
            "FOR EACH ROW EXECUTE FUNCTION security.reject_authority_history_update()"
        )


def downgrade() -> None:
    for table in (
        "knowledge.capability_plan_pins",
        "knowledge.capability_events",
        "quality.capability_experiments",
        "knowledge.capability_versions",
        "knowledge.capability_families",
    ):
        op.execute(f"DROP TABLE {table}")
