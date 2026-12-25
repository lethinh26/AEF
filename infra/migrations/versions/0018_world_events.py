"""Signed world event inbox, immutable source provenance and monotonic cursors."""

from alembic import op

revision = "0018_world_events"
down_revision = "0017_pr_delivery"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_source_connection_tenant_asset_id",
        "source_connections",
        ["tenant_id", "id", "asset_id"],
        schema="world",
    )
    op.execute("""
        CREATE TABLE world.signed_event_sources (
            tenant_id UUID NOT NULL,
            source_id UUID NOT NULL,
            asset_id UUID NOT NULL,
            kind VARCHAR(24) NOT NULL,
            binding JSONB NOT NULL,
            digest VARCHAR(71) NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (tenant_id, source_id),
            CONSTRAINT fk_signed_source_connection FOREIGN KEY (tenant_id, source_id, asset_id)
                REFERENCES world.source_connections(tenant_id, id, asset_id),
            CONSTRAINT fk_signed_source_asset FOREIGN KEY (tenant_id, asset_id)
                REFERENCES identity.assets(tenant_id, id),
            CONSTRAINT ck_signed_source_document CHECK (
                kind IN ('github_workflow_run', 'dependency_assertion')
                AND jsonb_typeof(binding) = 'object' AND digest ~ '^sha256:[0-9a-f]{64}$'
            )
        )
    """)
    op.execute("""
        CREATE TABLE world.signed_events (
            tenant_id UUID NOT NULL,
            source_id UUID NOT NULL,
            id UUID NOT NULL,
            entity_key VARCHAR(80) NOT NULL,
            entity_version BIGINT NOT NULL,
            occurred_at TIMESTAMPTZ NOT NULL,
            received_at TIMESTAMPTZ NOT NULL,
            payload JSONB NOT NULL,
            digest VARCHAR(71) NOT NULL,
            PRIMARY KEY (tenant_id, source_id, id),
            CONSTRAINT fk_signed_event_source FOREIGN KEY (tenant_id, source_id)
                REFERENCES world.signed_event_sources(tenant_id, source_id),
            CONSTRAINT uq_signed_event_logical UNIQUE
                (tenant_id, source_id, entity_key, entity_version, occurred_at, digest),
            CONSTRAINT ck_signed_event_document CHECK (
                entity_version > 0 AND jsonb_typeof(payload) = 'object'
                AND digest ~ '^sha256:[0-9a-f]{64}$'
            )
        )
    """)
    op.execute("""
        CREATE INDEX ix_signed_event_head ON world.signed_events
            (tenant_id, source_id, entity_key, entity_version DESC, occurred_at DESC)
    """)
    op.execute("""
        CREATE TABLE world.signed_event_deliveries (
            tenant_id UUID NOT NULL,
            source_id UUID NOT NULL,
            delivery_id UUID NOT NULL,
            event_id UUID NOT NULL,
            body_digest VARCHAR(71) NOT NULL,
            received_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (tenant_id, source_id, delivery_id),
            CONSTRAINT fk_signed_delivery_event FOREIGN KEY (tenant_id, source_id, event_id)
                REFERENCES world.signed_events(tenant_id, source_id, id),
            CONSTRAINT ck_signed_delivery_digest CHECK (body_digest ~ '^sha256:[0-9a-f]{64}$')
        )
    """)
    op.execute("""
        CREATE INDEX ix_signed_delivery_event ON world.signed_event_deliveries
            (tenant_id, source_id, event_id)
    """)
    op.execute("""
        CREATE TABLE world.signed_event_cursors (
            tenant_id UUID NOT NULL,
            source_id UUID NOT NULL,
            event_count BIGINT NOT NULL,
            delivery_count BIGINT NOT NULL,
            max_event_time TIMESTAMPTZ NOT NULL,
            last_received_at TIMESTAMPTZ NOT NULL,
            last_delivery_id UUID NOT NULL,
            PRIMARY KEY (tenant_id, source_id),
            CONSTRAINT fk_signed_cursor_source FOREIGN KEY (tenant_id, source_id)
                REFERENCES world.signed_event_sources(tenant_id, source_id),
            CONSTRAINT fk_signed_cursor_delivery FOREIGN KEY
                (tenant_id, source_id, last_delivery_id)
                REFERENCES world.signed_event_deliveries(tenant_id, source_id, delivery_id),
            CONSTRAINT ck_signed_cursor_counts CHECK (
                event_count > 0 AND delivery_count >= event_count
            )
        )
    """)
    for table in ("signed_event_sources", "signed_events", "signed_event_deliveries"):
        op.execute(
            f"CREATE TRIGGER signed_event_history_immutable BEFORE UPDATE ON world.{table} "
            "FOR EACH ROW EXECUTE FUNCTION security.reject_authority_history_update()"
        )
    op.execute("""
        CREATE FUNCTION world.guard_signed_event_cursor() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            event_time TIMESTAMPTZ;
            receipt_time TIMESTAMPTZ;
            receipt_event UUID;
            aliases BIGINT;
        BEGIN
            SELECT e.occurred_at, d.received_at, d.event_id
            INTO event_time, receipt_time, receipt_event
            FROM world.signed_event_deliveries d
            JOIN world.signed_events e ON (e.tenant_id, e.source_id, e.id) =
                (d.tenant_id, d.source_id, d.event_id)
            WHERE (d.tenant_id, d.source_id, d.delivery_id) =
                (NEW.tenant_id, NEW.source_id, NEW.last_delivery_id);
            IF NOT FOUND OR NEW.last_received_at IS DISTINCT FROM receipt_time THEN
                RAISE EXCEPTION 'signed cursor receipt mismatch' USING ERRCODE = '23514';
            END IF;
            SELECT count(*) INTO aliases FROM world.signed_event_deliveries
            WHERE (tenant_id, source_id, event_id) = (NEW.tenant_id, NEW.source_id, receipt_event);
            IF TG_OP = 'INSERT' THEN
                IF NEW.event_count <> 1 OR NEW.delivery_count <> 1 OR aliases <> 1
                    OR NEW.max_event_time IS DISTINCT FROM event_time THEN
                    RAISE EXCEPTION 'invalid initial signed cursor' USING ERRCODE = '23514';
                END IF;
            ELSIF (NEW.tenant_id, NEW.source_id) IS DISTINCT FROM (OLD.tenant_id, OLD.source_id)
                OR NEW.last_delivery_id = OLD.last_delivery_id
                OR NEW.last_received_at < OLD.last_received_at
                OR NEW.max_event_time IS DISTINCT FROM greatest(OLD.max_event_time, event_time)
                OR NEW.delivery_count <> OLD.delivery_count + 1
                OR NEW.event_count <> OLD.event_count + (CASE WHEN aliases = 1 THEN 1 ELSE 0 END) THEN
                RAISE EXCEPTION 'nonmonotonic signed cursor' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER signed_event_cursor_guard BEFORE INSERT OR UPDATE ON world.signed_event_cursors
        FOR EACH ROW EXECUTE FUNCTION world.guard_signed_event_cursor()
    """)


def downgrade() -> None:
    for table in (
        "signed_event_cursors",
        "signed_event_deliveries",
        "signed_events",
        "signed_event_sources",
    ):
        op.execute(f"DROP TABLE world.{table}")
    op.execute("DROP FUNCTION world.guard_signed_event_cursor()")
    op.drop_constraint(
        "uq_source_connection_tenant_asset_id", "source_connections", schema="world", type_="unique"
    )
