"""Tenant provider profiles, probe receipts and immutable invocation grants."""

from alembic import op

revision = "0014_provider_registry"
down_revision = "0013_portfolio_scheduler"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE security.provider_profile_versions (
            tenant_id UUID NOT NULL REFERENCES identity.organizations(id),
            provider_id VARCHAR(80) NOT NULL,
            version INTEGER NOT NULL,
            profile JSONB NOT NULL,
            digest VARCHAR(71) NOT NULL,
            actor_id UUID NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (tenant_id, provider_id, version),
            CONSTRAINT ck_provider_profile_version CHECK (version > 0 AND jsonb_typeof(profile) = 'object')
        )
    """)
    op.execute("""
        CREATE TABLE security.provider_current (
            tenant_id UUID NOT NULL,
            provider_id VARCHAR(80) NOT NULL,
            version INTEGER NOT NULL,
            revoked BOOLEAN NOT NULL,
            PRIMARY KEY (tenant_id, provider_id),
            CONSTRAINT fk_provider_current_version FOREIGN KEY (tenant_id, provider_id, version)
                REFERENCES security.provider_profile_versions(tenant_id, provider_id, version)
        )
    """)
    op.execute("""
        CREATE TABLE security.provider_probe_attempts (
            id UUID PRIMARY KEY,
            tenant_id UUID NOT NULL,
            provider_id VARCHAR(80) NOT NULL,
            profile_version INTEGER NOT NULL,
            operation_id UUID NOT NULL,
            actor_id UUID NOT NULL,
            started_at TIMESTAMPTZ NOT NULL,
            completed_at TIMESTAMPTZ,
            result JSONB,
            CONSTRAINT fk_provider_probe_profile FOREIGN KEY (tenant_id, provider_id, profile_version)
                REFERENCES security.provider_profile_versions(tenant_id, provider_id, version),
            CONSTRAINT uq_provider_probe_operation UNIQUE(tenant_id, operation_id),
            CONSTRAINT ck_provider_probe_result CHECK ((completed_at IS NULL AND result IS NULL) OR
                (completed_at IS NOT NULL AND result IS NOT NULL AND jsonb_typeof(result) = 'object'))
        )
    """)
    op.execute(
        "CREATE INDEX ix_provider_probe_time ON security.provider_probe_attempts(tenant_id, started_at)"
    )
    op.execute("""
        CREATE TABLE security.provider_grants (
            id UUID PRIMARY KEY,
            tenant_id UUID NOT NULL,
            mission_id UUID NOT NULL,
            provider_id VARCHAR(80) NOT NULL,
            profile_version INTEGER NOT NULL,
            authority_epoch BIGINT NOT NULL,
            "grant" JSONB NOT NULL,
            digest VARCHAR(71) NOT NULL,
            actor_id UUID NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            CONSTRAINT fk_provider_grant_profile FOREIGN KEY (tenant_id, provider_id, profile_version)
                REFERENCES security.provider_profile_versions(tenant_id, provider_id, version),
            CONSTRAINT fk_provider_grant_mission FOREIGN KEY (tenant_id, mission_id)
                REFERENCES missions.missions(tenant_id, id),
            CONSTRAINT uq_provider_grant_binding UNIQUE(tenant_id, mission_id, provider_id, profile_version, authority_epoch),
            CONSTRAINT ck_provider_grant_binding CHECK (authority_epoch > 0 AND jsonb_typeof("grant") = 'object')
        )
    """)
    for table in ("provider_profile_versions", "provider_grants"):
        op.execute(
            f"CREATE TRIGGER provider_history_immutable BEFORE UPDATE ON security.{table} "
            "FOR EACH ROW EXECUTE FUNCTION security.reject_authority_history_update()"
        )
    op.execute("""
        CREATE FUNCTION security.guard_probe_receipt() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.completed_at IS NOT NULL OR NEW.completed_at IS NULL OR
                (to_jsonb(OLD) - 'completed_at' - 'result') IS DISTINCT FROM
                (to_jsonb(NEW) - 'completed_at' - 'result') THEN
                RAISE EXCEPTION 'provider probe receipt is immutable' USING ERRCODE = '55000';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute(
        "CREATE TRIGGER provider_probe_receipt_guard BEFORE UPDATE ON security.provider_probe_attempts "
        "FOR EACH ROW EXECUTE FUNCTION security.guard_probe_receipt()"
    )


def downgrade() -> None:
    for table in (
        "provider_grants",
        "provider_probe_attempts",
        "provider_current",
        "provider_profile_versions",
    ):
        op.execute(f"DROP TABLE security.{table}")
    op.execute("DROP FUNCTION security.guard_probe_receipt()")
