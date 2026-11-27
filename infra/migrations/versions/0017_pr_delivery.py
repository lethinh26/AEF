"""Durable one-shot pull request delivery and read-only recovery."""

from alembic import op

revision = "0017_pr_delivery"
down_revision = "0016_capability_registry"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE missions.pr_delivery_intents (
            operation_id UUID PRIMARY KEY,
            tenant_id UUID NOT NULL,
            mission_id UUID NOT NULL,
            plan_version INTEGER NOT NULL,
            principal_id UUID NOT NULL,
            permit_id UUID NOT NULL UNIQUE REFERENCES security.action_permits(id),
            request_digest VARCHAR(71) NOT NULL,
            pin_digest VARCHAR(71) NOT NULL,
            pins JSONB NOT NULL,
            state VARCHAR(24) NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            remote_number BIGINT,
            evidence_digest VARCHAR(71),
            CONSTRAINT uq_pr_delivery_mission UNIQUE (tenant_id, mission_id),
            CONSTRAINT fk_pr_delivery_plan FOREIGN KEY (tenant_id, mission_id, plan_version)
                REFERENCES missions.mission_versions(tenant_id, mission_id, version),
            CONSTRAINT fk_pr_delivery_operation FOREIGN KEY (tenant_id, operation_id)
                REFERENCES security.action_permits(tenant_id, operation_id),
            CONSTRAINT ck_pr_delivery_pins CHECK (
                jsonb_typeof(pins) = 'object'
                AND request_digest ~ '^sha256:[0-9a-f]{64}$'
                AND pin_digest ~ '^sha256:[0-9a-f]{64}$'
                AND updated_at >= created_at
            ),
            CONSTRAINT ck_pr_delivery_state CHECK (
                state IN ('prepared', 'dispatching', 'uncertain', 'blocked', 'observed')
                AND ((state = 'observed' AND remote_number > 0
                      AND remote_number IS NOT NULL AND evidence_digest IS NOT NULL
                      AND evidence_digest ~ '^sha256:[0-9a-f]{64}$')
                     OR (state <> 'observed' AND remote_number IS NULL AND evidence_digest IS NULL))
            )
        )
    """)
    op.execute("""
        CREATE FUNCTION missions.guard_pr_delivery_intent() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF (to_jsonb(NEW) - ARRAY['state','updated_at','remote_number','evidence_digest'])
                IS DISTINCT FROM
               (to_jsonb(OLD) - ARRAY['state','updated_at','remote_number','evidence_digest'])
               OR NEW.updated_at < OLD.updated_at
               OR NOT (
                   (OLD.state = 'prepared' AND NEW.state IN ('dispatching','blocked'))
                   OR (OLD.state = 'dispatching' AND NEW.state IN ('uncertain','observed'))
                   OR (OLD.state = 'uncertain' AND NEW.state = 'observed')
               )
            THEN
                RAISE EXCEPTION 'invalid PR delivery mutation';
            END IF;
            RETURN NEW;
        END
        $$
    """)
    op.execute("""
        CREATE TRIGGER guard_pr_delivery_intent BEFORE UPDATE
        ON missions.pr_delivery_intents FOR EACH ROW
        EXECUTE FUNCTION missions.guard_pr_delivery_intent()
    """)


def downgrade() -> None:
    op.execute("DROP TABLE missions.pr_delivery_intents")
    op.execute("DROP FUNCTION missions.guard_pr_delivery_intent()")
