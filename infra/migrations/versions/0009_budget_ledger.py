"""Add durable budget accounts and operation reservations.

Revision ID: 0009_budget_ledger
Revises: 0008_oidc_identity
"""

from alembic import op

revision = "0009_budget_ledger"
down_revision = "0008_oidc_identity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE portfolio.budget_accounts (
            id UUID PRIMARY KEY,
            tenant_id UUID NOT NULL REFERENCES identity.organizations(id),
            scope VARCHAR(20) NOT NULL,
            scope_id UUID NOT NULL,
            goal_id UUID,
            goal_version INTEGER,
            month_start DATE,
            blocked BOOLEAN NOT NULL DEFAULT false,
            limit_cost_microusd BIGINT NOT NULL,
            reserved_cost_microusd BIGINT NOT NULL DEFAULT 0,
            spent_cost_microusd BIGINT NOT NULL DEFAULT 0,
            limit_requests BIGINT NOT NULL,
            reserved_requests BIGINT NOT NULL DEFAULT 0,
            spent_requests BIGINT NOT NULL DEFAULT 0,
            limit_steps BIGINT NOT NULL,
            reserved_steps BIGINT NOT NULL DEFAULT 0,
            spent_steps BIGINT NOT NULL DEFAULT 0,
            limit_seconds BIGINT NOT NULL,
            reserved_seconds BIGINT NOT NULL DEFAULT 0,
            spent_seconds BIGINT NOT NULL DEFAULT 0,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT uq_budget_accounts_tenant_id UNIQUE (tenant_id, id),
            CONSTRAINT uq_budget_accounts_scope UNIQUE NULLS NOT DISTINCT
                (tenant_id, scope, scope_id, month_start),
            CONSTRAINT fk_budget_accounts_goal FOREIGN KEY (tenant_id, goal_id)
                REFERENCES planning.goals(tenant_id, id),
            CONSTRAINT ck_budget_accounts_scope CHECK (
                (scope = 'tenant_month' AND scope_id = tenant_id AND goal_id IS NULL
                    AND goal_version IS NULL
                    AND month_start IS NOT NULL AND extract(day from month_start) = 1)
                OR (scope = 'goal_month' AND goal_id IS NOT NULL AND scope_id = goal_id
                    AND goal_version IS NOT NULL AND goal_version > 0
                    AND month_start IS NOT NULL AND extract(day from month_start) = 1)
                OR (scope = 'mission' AND goal_id IS NOT NULL AND goal_version IS NOT NULL
                    AND goal_version > 0 AND month_start IS NULL)
            ),
            CONSTRAINT ck_budget_accounts_cost_microusd CHECK (
                limit_cost_microusd BETWEEN 0 AND 1000000000000000 AND reserved_cost_microusd >= 0 AND spent_cost_microusd >= 0
                AND (blocked OR reserved_cost_microusd::numeric + spent_cost_microusd::numeric <= limit_cost_microusd)
            ),
            CONSTRAINT ck_budget_accounts_requests CHECK (
                limit_requests BETWEEN 0 AND 1000000000000000 AND reserved_requests >= 0 AND spent_requests >= 0
                AND (blocked OR reserved_requests::numeric + spent_requests::numeric <= limit_requests)
            ),
            CONSTRAINT ck_budget_accounts_steps CHECK (
                limit_steps BETWEEN 0 AND 1000000000000000 AND reserved_steps >= 0 AND spent_steps >= 0
                AND (blocked OR reserved_steps::numeric + spent_steps::numeric <= limit_steps)
            ),
            CONSTRAINT ck_budget_accounts_seconds CHECK (
                limit_seconds BETWEEN 0 AND 1000000000000000 AND reserved_seconds >= 0 AND spent_seconds >= 0
                AND (blocked OR reserved_seconds::numeric + spent_seconds::numeric <= limit_seconds)
            )
        )
    """)
    op.execute("""
        CREATE TABLE portfolio.budget_reservations (
            id UUID PRIMARY KEY,
            tenant_id UUID NOT NULL,
            goal_id UUID NOT NULL,
            goal_version INTEGER NOT NULL,
            mission_id UUID NOT NULL,
            operation_id UUID NOT NULL,
            action_digest VARCHAR(71) NOT NULL,
            request_digest VARCHAR(71) NOT NULL,
            month_start DATE NOT NULL,
            tenant_account_id UUID NOT NULL,
            goal_account_id UUID NOT NULL,
            mission_account_id UUID NOT NULL,
            status VARCHAR(20) NOT NULL,
            hold_cost_microusd BIGINT NOT NULL,
            actual_cost_microusd BIGINT,
            hold_requests BIGINT NOT NULL,
            actual_requests BIGINT,
            hold_steps BIGINT NOT NULL,
            actual_steps BIGINT,
            hold_seconds BIGINT NOT NULL,
            actual_seconds BIGINT,
            created_at TIMESTAMPTZ NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL,
            claim_id UUID,
            started_at TIMESTAMPTZ,
            finished_at TIMESTAMPTZ,
            release_reason VARCHAR(30),
            cost_measured BOOLEAN,
            evidence_digest VARCHAR(71),
            CONSTRAINT uq_budget_reservations_operation UNIQUE (tenant_id, operation_id),
            CONSTRAINT fk_budget_reservations_goal FOREIGN KEY (tenant_id, goal_id)
                REFERENCES planning.goals(tenant_id, id),
            CONSTRAINT fk_budget_reservations_tenant_account
                FOREIGN KEY (tenant_id, tenant_account_id)
                REFERENCES portfolio.budget_accounts(tenant_id, id),
            CONSTRAINT fk_budget_reservations_goal_account
                FOREIGN KEY (tenant_id, goal_account_id)
                REFERENCES portfolio.budget_accounts(tenant_id, id),
            CONSTRAINT fk_budget_reservations_mission_account
                FOREIGN KEY (tenant_id, mission_account_id)
                REFERENCES portfolio.budget_accounts(tenant_id, id),
            CONSTRAINT ck_budget_reservations_distinct_accounts CHECK (
                tenant_account_id <> goal_account_id AND tenant_account_id <> mission_account_id
                AND goal_account_id <> mission_account_id
            ),
            CONSTRAINT ck_budget_reservations_goal_version CHECK (goal_version > 0),
            CONSTRAINT ck_budget_reservations_month CHECK (extract(day from month_start) = 1),
            CONSTRAINT ck_budget_reservations_expiry CHECK (expires_at > created_at),
            CONSTRAINT ck_budget_reservations_digest CHECK (
                action_digest ~ '^sha256:[0-9a-f]{64}$' AND request_digest ~ '^sha256:[0-9a-f]{64}$'
            ),
            CONSTRAINT ck_budget_reservations_evidence CHECK (
                evidence_digest IS NULL OR evidence_digest ~ '^sha256:[0-9a-f]{64}$'
            ),
            CONSTRAINT ck_budget_reservations_cost_microusd CHECK (
                hold_cost_microusd BETWEEN 0 AND 1000000000000000
                AND (actual_cost_microusd IS NULL OR actual_cost_microusd BETWEEN 0 AND 1000000000000000)
            ),
            CONSTRAINT ck_budget_reservations_requests CHECK (
                hold_requests BETWEEN 1 AND 1000000000000000
                AND (actual_requests IS NULL OR actual_requests BETWEEN 1 AND 1000000000000000)
            ),
            CONSTRAINT ck_budget_reservations_steps CHECK (
                hold_steps BETWEEN 1 AND 1000000000000000
                AND (actual_steps IS NULL OR actual_steps BETWEEN 1 AND 1000000000000000)
            ),
            CONSTRAINT ck_budget_reservations_seconds CHECK (
                hold_seconds BETWEEN 1 AND 1000000000000000
                AND (actual_seconds IS NULL OR actual_seconds BETWEEN 0 AND 1000000000000000)
            ),
            CONSTRAINT ck_budget_reservations_state CHECK (
                (
                    status = 'reserved' AND claim_id IS NULL AND started_at IS NULL
                    AND finished_at IS NULL AND release_reason IS NULL
                    AND evidence_digest IS NULL AND cost_measured IS NULL
                    AND actual_cost_microusd IS NULL AND actual_requests IS NULL
                    AND actual_steps IS NULL AND actual_seconds IS NULL
                ) OR (
                    status = 'started' AND claim_id IS NOT NULL AND started_at IS NOT NULL
                    AND finished_at IS NULL AND release_reason IS NULL
                    AND evidence_digest IS NULL AND cost_measured IS NULL
                    AND actual_cost_microusd IS NULL AND actual_requests IS NULL
                    AND actual_steps IS NULL AND actual_seconds IS NULL
                ) OR (
                    status = 'released' AND claim_id IS NULL AND started_at IS NULL
                    AND finished_at IS NOT NULL AND release_reason IS NOT NULL
                    AND release_reason IN ('cancelled_before_start', 'lease_expired')
                    AND evidence_digest IS NULL AND cost_measured IS NULL
                    AND actual_cost_microusd IS NULL AND actual_requests IS NULL
                    AND actual_steps IS NULL AND actual_seconds IS NULL
                ) OR (
                    status IN ('settled', 'overrun') AND claim_id IS NOT NULL
                    AND started_at IS NOT NULL AND finished_at IS NOT NULL
                    AND release_reason IS NULL AND evidence_digest IS NOT NULL
                    AND cost_measured IS NOT NULL AND actual_cost_microusd IS NOT NULL
                    AND actual_requests IS NOT NULL AND actual_steps IS NOT NULL AND actual_seconds IS NOT NULL
                    AND (cost_measured OR actual_cost_microusd >= hold_cost_microusd)
                    AND ((status = 'overrun') = (actual_cost_microusd > hold_cost_microusd
                        OR actual_requests > hold_requests OR actual_steps > hold_steps
                        OR actual_seconds > hold_seconds))
                )
            ),
            CONSTRAINT ck_budget_reservations_times CHECK (
                (started_at IS NULL OR (started_at >= created_at AND started_at < expires_at))
                AND (finished_at IS NULL OR (finished_at >= created_at AND
                    (started_at IS NULL OR finished_at >= started_at)))
                AND (release_reason IS DISTINCT FROM 'lease_expired' OR finished_at >= expires_at)
            )
        )
    """)
    op.execute("""
        CREATE INDEX ix_budget_reservations_expiry
            ON portfolio.budget_reservations (tenant_id, status, expires_at)
    """)
    op.execute("""
        CREATE INDEX ix_budget_reservations_mission
            ON portfolio.budget_reservations (tenant_id, mission_id)
    """)


def downgrade() -> None:
    op.execute("DROP TABLE portfolio.budget_reservations")
    op.execute("DROP TABLE portfolio.budget_accounts")
