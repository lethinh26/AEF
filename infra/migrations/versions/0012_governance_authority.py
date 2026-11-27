"""Durable governance policy, revocation, approval and one-use permits.

Revision ID: 0012_governance_authority
Revises: 0011_mission_state
"""

from alembic import op

revision = "0012_governance_authority"
down_revision = "0011_mission_state"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE security.global_authority (
            id INTEGER NOT NULL,
            epoch INTEGER NOT NULL,
            PRIMARY KEY (id),
            CONSTRAINT ck_global_authority CHECK (id = 1 AND epoch BETWEEN 1 AND 2147483647)
        )
    """)
    op.execute("""
        CREATE TABLE security.platform_admins (
            user_id UUID NOT NULL,
            PRIMARY KEY (user_id),
            FOREIGN KEY(user_id) REFERENCES identity.users (id)
        )
    """)
    op.execute("""
        CREATE TABLE security.policy_versions (
            tenant_id UUID NOT NULL,
            version INTEGER NOT NULL,
            policy JSONB NOT NULL,
            digest VARCHAR(71) NOT NULL,
            actor_id UUID NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL,
            PRIMARY KEY (tenant_id, version),
            CONSTRAINT ck_authority_policy_version CHECK (version > 0),
            CONSTRAINT ck_authority_policy_object CHECK (jsonb_typeof(policy) = 'object'),
            FOREIGN KEY(tenant_id) REFERENCES identity.organizations (id)
        )
    """)
    op.execute("""
        CREATE TABLE security.tenant_authority (
            tenant_id UUID NOT NULL,
            policy_version INTEGER NOT NULL,
            epoch INTEGER NOT NULL,
            PRIMARY KEY (tenant_id),
            CONSTRAINT fk_authority_current_policy FOREIGN KEY(tenant_id, policy_version) REFERENCES security.policy_versions (tenant_id, version),
            CONSTRAINT ck_tenant_authority_epoch CHECK (epoch BETWEEN 1 AND 2147483647),
            FOREIGN KEY(tenant_id) REFERENCES identity.organizations (id)
        )
    """)
    op.execute("""
        CREATE TABLE security.authority_controls (
            id UUID NOT NULL,
            tenant_id UUID,
            goal_id UUID,
            mission_id UUID,
            asset_id UUID,
            principal_id UUID,
            mode VARCHAR(24) NOT NULL,
            created_by UUID NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL,
            cleared_by UUID,
            cleared_at TIMESTAMP WITH TIME ZONE,
            PRIMARY KEY (id),
            CONSTRAINT ck_authority_control_mode CHECK (mode IN ('STOP','FREEZE_WRITE','REVOKE','QUARANTINE')),
            CONSTRAINT ck_authority_control_scope CHECK (tenant_id IS NOT NULL OR (goal_id IS NULL AND mission_id IS NULL AND asset_id IS NULL AND principal_id IS NULL)),
            CONSTRAINT ck_authority_control_clear CHECK ((cleared_at IS NULL AND cleared_by IS NULL) OR (cleared_at IS NOT NULL AND cleared_by IS NOT NULL AND cleared_at >= created_at AND mode <> 'REVOKE')),
            FOREIGN KEY(tenant_id) REFERENCES identity.organizations (id)
        )
    """)
    op.execute("""
        CREATE TABLE security.warrants (
            mission_id UUID NOT NULL,
            version INTEGER NOT NULL,
            tenant_id UUID NOT NULL,
            policy_version INTEGER NOT NULL,
            principal_id UUID NOT NULL,
            warrant JSONB NOT NULL,
            digest VARCHAR(71) NOT NULL,
            eligibility_decision_id UUID NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL,
            PRIMARY KEY (mission_id, version),
            CONSTRAINT fk_authority_warrant_mission FOREIGN KEY(tenant_id, mission_id) REFERENCES missions.missions (tenant_id, id),
            CONSTRAINT fk_authority_warrant_policy FOREIGN KEY(tenant_id, policy_version) REFERENCES security.policy_versions (tenant_id, version),
            CONSTRAINT uq_authority_warrant_version UNIQUE (tenant_id, mission_id, version),
            CONSTRAINT ck_authority_warrant CHECK (version > 0 AND policy_version > 0 AND jsonb_typeof(warrant) = 'object')
        )
    """)
    op.execute("""
        CREATE TABLE security.policy_decisions (
            id UUID NOT NULL,
            tenant_id UUID NOT NULL,
            operation_id UUID,
            mission_id UUID NOT NULL,
            decision JSONB NOT NULL,
            outcome VARCHAR(32) NOT NULL,
            binding_digest VARCHAR(71),
            authority_epoch BIGINT,
            evaluated_at TIMESTAMP WITH TIME ZONE NOT NULL,
            approval_deadline TIMESTAMP WITH TIME ZONE,
            PRIMARY KEY (id),
            CONSTRAINT uq_authority_decision_tenant UNIQUE (tenant_id, id),
            CONSTRAINT ck_authority_decision_object CHECK (jsonb_typeof(decision) = 'object'),
            FOREIGN KEY(tenant_id) REFERENCES identity.organizations (id)
        )
    """)
    op.execute("""
        CREATE TABLE security.approvals (
            id UUID NOT NULL,
            tenant_id UUID NOT NULL,
            decision_id UUID NOT NULL,
            operation_id UUID NOT NULL,
            binding_digest VARCHAR(71) NOT NULL,
            approver_id UUID NOT NULL,
            status VARCHAR(12) NOT NULL,
            decided_at TIMESTAMP WITH TIME ZONE NOT NULL,
            expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
            consumed_at TIMESTAMP WITH TIME ZONE,
            consumed_by UUID,
            PRIMARY KEY (id),
            CONSTRAINT fk_authority_approval_decision FOREIGN KEY(tenant_id, decision_id) REFERENCES security.policy_decisions (tenant_id, id),
            CONSTRAINT uq_authority_approval_once UNIQUE (tenant_id, operation_id, binding_digest, approver_id),
            CONSTRAINT ck_authority_approval_status CHECK (status IN ('approved','rejected')),
            CONSTRAINT ck_authority_approval_expiry CHECK (expires_at > decided_at),
            CONSTRAINT ck_authority_approval_consume CHECK ((consumed_at IS NULL AND consumed_by IS NULL) OR (consumed_at IS NOT NULL AND consumed_by IS NOT NULL AND status = 'approved' AND consumed_at >= decided_at AND consumed_at < expires_at)),
            FOREIGN KEY(approver_id) REFERENCES identity.users (id)
        )
    """)
    op.execute("""
        CREATE TABLE security.action_permits (
            id UUID NOT NULL,
            tenant_id UUID NOT NULL,
            mission_id UUID NOT NULL,
            decision_id UUID NOT NULL,
            operation_id UUID NOT NULL,
            budget_reservation_id UUID NOT NULL,
            permit JSONB NOT NULL,
            digest VARCHAR(71) NOT NULL,
            authority_epoch BIGINT NOT NULL,
            state VARCHAR(24) NOT NULL,
            issued_at TIMESTAMP WITH TIME ZONE NOT NULL,
            expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
            claimed_at TIMESTAMP WITH TIME ZONE,
            settled_at TIMESTAMP WITH TIME ZONE,
            outcome VARCHAR(32),
            result_digest VARCHAR(71),
            PRIMARY KEY (id),
            CONSTRAINT fk_authority_permit_decision FOREIGN KEY(tenant_id, decision_id) REFERENCES security.policy_decisions (tenant_id, id),
            CONSTRAINT fk_authority_permit_mission FOREIGN KEY(tenant_id, mission_id) REFERENCES missions.missions (tenant_id, id),
            CONSTRAINT uq_authority_permit_operation UNIQUE (tenant_id, operation_id),
            CONSTRAINT uq_authority_permit_budget UNIQUE (budget_reservation_id),
            CONSTRAINT ck_authority_permit_state CHECK (state IN ('issued','claimed','revoked','cancel_requested','settled')),
            CONSTRAINT ck_authority_permit_state_times CHECK ((state IN ('issued','revoked') AND claimed_at IS NULL AND settled_at IS NULL) OR (state IN ('claimed','cancel_requested') AND claimed_at IS NOT NULL AND settled_at IS NULL) OR (state = 'settled' AND claimed_at IS NOT NULL AND settled_at IS NOT NULL)),
            CONSTRAINT ck_authority_permit_expiry CHECK (expires_at > issued_at AND (claimed_at IS NULL OR claimed_at < expires_at)),
            CONSTRAINT ck_authority_permit_object CHECK (jsonb_typeof(permit) = 'object'),
            UNIQUE (decision_id),
            FOREIGN KEY(budget_reservation_id) REFERENCES portfolio.budget_reservations (id)
        )
    """)
    op.execute("""
        CREATE INDEX ix_authority_control_tenant ON security.authority_controls (tenant_id, cleared_at)
    """)
    op.execute("""
        CREATE INDEX ix_authority_decision_operation ON security.policy_decisions (tenant_id, operation_id, evaluated_at)
    """)
    op.execute("""
        CREATE INDEX ix_authority_approval_operation ON security.approvals (tenant_id, operation_id, binding_digest)
    """)
    op.execute("""
        CREATE INDEX ix_authority_permit_tenant_state ON security.action_permits (tenant_id, state)
    """)
    # A global fence exists even when every tenant is unprovisioned. No default
    # tenant policy, authority grant, principal or admin is provisioned.
    op.execute("INSERT INTO security.global_authority (id, epoch) VALUES (1, 1)")
    op.execute("""
        CREATE FUNCTION security.bump_tenant_authority(p_tenant uuid)
        RETURNS void LANGUAGE plpgsql AS $$
        BEGIN
            UPDATE security.tenant_authority SET epoch = epoch + 1
            WHERE tenant_id = p_tenant;
            UPDATE security.action_permits
            SET state = CASE WHEN state = 'issued' THEN 'revoked' ELSE 'cancel_requested' END
            WHERE tenant_id = p_tenant AND state IN ('issued','claimed');
        END;
        $$
    """)
    # Invalidate outstanding authority if existing owner/identity/goal writers
    # change a relevant row outside this service. These are transaction-local
    # changes, not async notifications. Both old and new scopes are fenced.
    op.execute("""
        CREATE FUNCTION security.invalidate_authority_row() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                PERFORM security.bump_tenant_authority(OLD.tenant_id);
            END IF;
            IF TG_OP = 'INSERT' THEN
                PERFORM security.bump_tenant_authority(NEW.tenant_id);
            ELSIF TG_OP = 'UPDATE' AND NEW.tenant_id IS DISTINCT FROM OLD.tenant_id THEN
                PERFORM security.bump_tenant_authority(NEW.tenant_id);
            END IF;
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION security.invalidate_organization() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM security.bump_tenant_authority(NEW.id);
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION security.invalidate_user() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE target uuid;
        BEGIN
            FOR target IN SELECT DISTINCT tenant_id FROM identity.memberships
                WHERE user_id = NEW.id ORDER BY tenant_id
            LOOP
                PERFORM security.bump_tenant_authority(target);
            END LOOP;
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER authority_membership_changed
        AFTER INSERT OR UPDATE OR DELETE ON identity.memberships
        FOR EACH ROW EXECUTE FUNCTION security.invalidate_authority_row()
    """)
    op.execute("""
        CREATE TRIGGER authority_asset_acl_changed
        AFTER INSERT OR UPDATE OR DELETE ON identity.asset_acl
        FOR EACH ROW EXECUTE FUNCTION security.invalidate_authority_row()
    """)
    op.execute("""
        CREATE TRIGGER authority_asset_changed
        AFTER UPDATE OF tenant_id, status, canonical_ref, metadata, asset_type ON identity.assets
        FOR EACH ROW WHEN (
            OLD.tenant_id IS DISTINCT FROM NEW.tenant_id OR OLD.status IS DISTINCT FROM NEW.status
            OR OLD.canonical_ref IS DISTINCT FROM NEW.canonical_ref OR OLD.metadata IS DISTINCT FROM NEW.metadata
            OR OLD.asset_type IS DISTINCT FROM NEW.asset_type
        ) EXECUTE FUNCTION security.invalidate_authority_row()
    """)
    op.execute("""
        CREATE TRIGGER authority_goal_changed
        AFTER UPDATE OF tenant_id, owner_id, current_version, status ON planning.goals
        FOR EACH ROW WHEN (
            OLD.tenant_id IS DISTINCT FROM NEW.tenant_id OR OLD.owner_id IS DISTINCT FROM NEW.owner_id
            OR OLD.current_version IS DISTINCT FROM NEW.current_version OR OLD.status IS DISTINCT FROM NEW.status
        ) EXECUTE FUNCTION security.invalidate_authority_row()
    """)
    op.execute("""
        CREATE TRIGGER authority_goal_version_changed
        AFTER UPDATE OR DELETE ON planning.goal_versions
        FOR EACH ROW EXECUTE FUNCTION security.invalidate_authority_row()
    """)
    op.execute("""
        CREATE TRIGGER authority_organization_changed
        AFTER UPDATE OF status ON identity.organizations
        FOR EACH ROW WHEN (OLD.status IS DISTINCT FROM NEW.status)
        EXECUTE FUNCTION security.invalidate_organization()
    """)
    op.execute("""
        CREATE TRIGGER authority_user_changed
        AFTER UPDATE OF status ON identity.users
        FOR EACH ROW WHEN (OLD.status IS DISTINCT FROM NEW.status)
        EXECUTE FUNCTION security.invalidate_user()
    """)
    # End the prior action phase's outstanding permits. A later repair
    # attempt must use a new logical operation/permit even for the same args.
    # Ordinary mission checkpoint writes do not invalidate its own warrant.
    op.execute("""
        CREATE FUNCTION security.invalidate_mission_permits() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            UPDATE security.action_permits
            SET state = CASE WHEN state = 'issued' THEN 'revoked' ELSE 'cancel_requested' END
            WHERE tenant_id = OLD.tenant_id AND mission_id = OLD.id
              AND state IN ('issued','claimed');
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER authority_mission_phase_changed
        AFTER UPDATE OF state, current_plan_version, warrant_digest ON missions.missions
        FOR EACH ROW WHEN (
            (OLD.state IS DISTINCT FROM NEW.state AND (
                OLD.state IN ('EXECUTING','DELIVERING')
                OR NEW.state IN ('CANCEL_REQUESTED','CANCELLED','REJECTED','FAILED','TIMED_OUT','EXPIRED','FAILED_DELIVERY')
            ))
            OR OLD.current_plan_version IS DISTINCT FROM NEW.current_plan_version
            OR (OLD.warrant_digest IS NOT NULL AND OLD.warrant_digest IS DISTINCT FROM NEW.warrant_digest)
        ) EXECUTE FUNCTION security.invalidate_mission_permits()
    """)
    op.execute("""
        CREATE FUNCTION security.reject_authority_history_update() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'authority history is immutable' USING ERRCODE = '55000';
        END;
        $$
    """)
    for table in ("policy_versions", "warrants", "policy_decisions"):
        op.execute(
            f"CREATE TRIGGER authority_history_immutable BEFORE UPDATE ON security.{table} "
            "FOR EACH ROW EXECUTE FUNCTION security.reject_authority_history_update()"
        )


def downgrade() -> None:
    op.execute("DROP TRIGGER authority_mission_phase_changed ON missions.missions")
    op.execute("DROP TRIGGER authority_user_changed ON identity.users")
    op.execute("DROP TRIGGER authority_organization_changed ON identity.organizations")
    op.execute("DROP TRIGGER authority_goal_version_changed ON planning.goal_versions")
    op.execute("DROP TRIGGER authority_goal_changed ON planning.goals")
    op.execute("DROP TRIGGER authority_asset_changed ON identity.assets")
    op.execute("DROP TRIGGER authority_asset_acl_changed ON identity.asset_acl")
    op.execute("DROP TRIGGER authority_membership_changed ON identity.memberships")
    op.execute("DROP FUNCTION security.invalidate_mission_permits()")
    op.execute("DROP FUNCTION security.invalidate_user()")
    op.execute("DROP FUNCTION security.invalidate_organization()")
    op.execute("DROP FUNCTION security.invalidate_authority_row()")
    op.execute("DROP FUNCTION security.bump_tenant_authority(uuid)")
    for table in (
        "action_permits",
        "approvals",
        "policy_decisions",
        "warrants",
        "authority_controls",
        "tenant_authority",
        "policy_versions",
        "platform_admins",
        "global_authority",
    ):
        op.execute(f"DROP TABLE security.{table}")
    op.execute("DROP FUNCTION security.reject_authority_history_update()")
