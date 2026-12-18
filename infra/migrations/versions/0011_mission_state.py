"""Mission aggregate, immutable plan/proposal versions, ledger and checkpoints.

Revision ID: 0011_mission_state
Revises: 0010_discovery_assessments

Static PostgreSQL DDL captured from the initial model schema.
"""

from alembic import op

revision = "0011_mission_state"
down_revision = "0010_discovery_assessments"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE missions.missions (
            id UUID NOT NULL,
            tenant_id UUID NOT NULL,
            goal_id UUID NOT NULL,
            goal_version INTEGER NOT NULL,
            asset_id UUID NOT NULL,
            opportunity_id UUID,
            current_plan_version INTEGER NOT NULL,
            row_version INTEGER NOT NULL,
            state VARCHAR(40) NOT NULL,
            warrant JSONB,
            warrant_version INTEGER,
            policy_version INTEGER,
            warrant_digest VARCHAR(71),
            repair_cycles INTEGER NOT NULL,
            repair_failures JSONB NOT NULL,
            candidate_artifact_digest VARCHAR(71),
            verified_artifact_digest VARCHAR(71),
            delivered_artifact_digest VARCHAR(71),
            started_at TIMESTAMP WITH TIME ZONE,
            execution_started_sequence INTEGER,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL,
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
            PRIMARY KEY (id),
            CONSTRAINT uq_missions_tenant_id UNIQUE (tenant_id, id),
            CONSTRAINT fk_missions_goal FOREIGN KEY(tenant_id, goal_id) REFERENCES planning.goals (tenant_id, id),
            CONSTRAINT fk_missions_goal_version FOREIGN KEY(goal_id, goal_version) REFERENCES planning.goal_versions (goal_id, version),
            CONSTRAINT fk_missions_asset FOREIGN KEY(tenant_id, asset_id) REFERENCES identity.assets (tenant_id, id),
            CONSTRAINT fk_missions_opportunity FOREIGN KEY(tenant_id, opportunity_id) REFERENCES analysis.opportunities (tenant_id, id),
            CONSTRAINT ck_missions_versions CHECK (goal_version > 0 AND current_plan_version > 0 AND row_version > 0),
            CONSTRAINT ck_missions_state CHECK (state IN ('PROPOSED', 'ELIGIBILITY_CHECK', 'REJECTED', 'NEEDS_EVIDENCE', 'APPROVED', 'RESERVING', 'PLANNING', 'WAITING_INPUT', 'EXECUTING', 'VERIFYING', 'BLOCKED', 'TIMED_OUT', 'REPAIRING', 'READY_TO_DELIVER', 'FAILED', 'WAITING_APPROVAL', 'DELIVERING', 'EXPIRED', 'PENDING_OUTCOME', 'COMPLETED_WITHOUT_OUTCOME', 'FAILED_DELIVERY', 'OUTCOME_VERIFIED', 'OUTCOME_INCONCLUSIVE', 'OUTCOME_NEGATIVE', 'CANCEL_REQUESTED', 'COMPENSATING', 'CANCELLED')),
            CONSTRAINT ck_missions_warrant CHECK ((warrant IS NULL AND warrant_version IS NULL AND policy_version IS NULL AND warrant_digest IS NULL)
                    OR (warrant IS NOT NULL AND jsonb_typeof(warrant) = 'object'
                        AND warrant_version IS NOT NULL AND warrant_version > 0
                        AND policy_version IS NOT NULL AND policy_version > 0 AND warrant_digest IS NOT NULL)),
            CONSTRAINT ck_missions_active_warrant CHECK (state IN ('PROPOSED','ELIGIBILITY_CHECK','REJECTED','NEEDS_EVIDENCE','CANCEL_REQUESTED','COMPENSATING','CANCELLED') OR warrant IS NOT NULL),
            CONSTRAINT ck_missions_repairs CHECK (jsonb_typeof(repair_failures) = 'array' AND repair_cycles BETWEEN 0 AND 10 AND jsonb_array_length(repair_failures) = repair_cycles),
            CONSTRAINT ck_missions_times CHECK (updated_at >= created_at AND (started_at IS NULL OR started_at >= created_at)),
            CONSTRAINT ck_missions_execution_sequence CHECK ((started_at IS NULL AND execution_started_sequence IS NULL) OR (started_at IS NOT NULL AND execution_started_sequence IS NOT NULL AND execution_started_sequence > 0 AND execution_started_sequence <= row_version)),
            CONSTRAINT ck_missions_verified_artifact CHECK (verified_artifact_digest IS NULL OR (candidate_artifact_digest IS NOT NULL AND verified_artifact_digest = candidate_artifact_digest)),
            CONSTRAINT ck_missions_delivered_artifact CHECK (delivered_artifact_digest IS NULL OR (verified_artifact_digest IS NOT NULL AND delivered_artifact_digest = verified_artifact_digest)),
            CONSTRAINT ck_missions_warrant_digest CHECK (warrant_digest IS NULL OR warrant_digest ~ '^sha256:[0-9a-f]{64}$'),
            CONSTRAINT ck_missions_candidate_artifact_digest CHECK (candidate_artifact_digest IS NULL OR candidate_artifact_digest ~ '^sha256:[0-9a-f]{64}$'),
            CONSTRAINT ck_missions_verified_artifact_digest CHECK (verified_artifact_digest IS NULL OR verified_artifact_digest ~ '^sha256:[0-9a-f]{64}$'),
            CONSTRAINT ck_missions_delivered_artifact_digest CHECK (delivered_artifact_digest IS NULL OR delivered_artifact_digest ~ '^sha256:[0-9a-f]{64}$')
        )
    """)
    op.execute("""
        CREATE TABLE missions.mission_versions (
            tenant_id UUID NOT NULL,
            mission_id UUID NOT NULL,
            version INTEGER NOT NULL,
            spec JSONB NOT NULL,
            spec_digest VARCHAR(71) NOT NULL,
            actor_id UUID NOT NULL,
            actor_type VARCHAR(32) NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL,
            PRIMARY KEY (mission_id, version),
            CONSTRAINT uq_mission_versions_tenant UNIQUE (tenant_id, mission_id, version),
            CONSTRAINT fk_mission_versions_mission FOREIGN KEY(tenant_id, mission_id) REFERENCES missions.missions (tenant_id, id),
            CONSTRAINT ck_mission_versions_positive CHECK (version > 0),
            CONSTRAINT ck_mission_versions_spec CHECK (jsonb_typeof(spec) = 'object'),
            CONSTRAINT ck_mission_versions_spec_digest CHECK (spec_digest ~ '^sha256:[0-9a-f]{64}$')
        )
    """)
    op.execute("""
        CREATE TABLE missions.checkpoints (
            id UUID NOT NULL,
            tenant_id UUID NOT NULL,
            mission_id UUID NOT NULL,
            sequence INTEGER NOT NULL,
            plan_version INTEGER NOT NULL,
            digest VARCHAR(71) NOT NULL,
            checkpoint JSONB NOT NULL,
            recorded_at TIMESTAMP WITH TIME ZONE NOT NULL,
            PRIMARY KEY (id),
            CONSTRAINT uq_checkpoints_tenant_mission_id UNIQUE (tenant_id, mission_id, id),
            CONSTRAINT uq_checkpoints_sequence UNIQUE (mission_id, sequence),
            CONSTRAINT fk_checkpoints_version FOREIGN KEY(tenant_id, mission_id, plan_version) REFERENCES missions.mission_versions (tenant_id, mission_id, version),
            CONSTRAINT ck_checkpoints_sequence CHECK (sequence > 0),
            CONSTRAINT ck_checkpoints_document CHECK (jsonb_typeof(checkpoint) = 'object'),
            CONSTRAINT ck_checkpoints_digest CHECK (digest ~ '^sha256:[0-9a-f]{64}$')
        )
    """)
    op.execute("""
        CREATE TABLE missions.mission_events (
            id UUID NOT NULL,
            tenant_id UUID NOT NULL,
            mission_id UUID NOT NULL,
            sequence INTEGER NOT NULL,
            plan_version INTEGER NOT NULL,
            operation_id UUID NOT NULL,
            event_type VARCHAR(120) NOT NULL,
            actor_id UUID NOT NULL,
            actor_type VARCHAR(32) NOT NULL,
            previous_state VARCHAR(40),
            state VARCHAR(40) NOT NULL,
            reason VARCHAR(80) NOT NULL,
            input_digest VARCHAR(71) NOT NULL,
            payload_digest VARCHAR(71) NOT NULL,
            previous_event_id UUID,
            gate_id UUID NOT NULL,
            gate_digest VARCHAR(71) NOT NULL,
            evidence_digest VARCHAR(71) NOT NULL,
            policy_decision_id UUID,
            spec_digest VARCHAR(71) NOT NULL,
            warrant_digest VARCHAR(71),
            artifact_digest VARCHAR(71),
            verification_id UUID,
            verification_digest VARCHAR(71),
            repair_failure_signature VARCHAR(71),
            checkpoint_id UUID,
            recorded_at TIMESTAMP WITH TIME ZONE NOT NULL,
            PRIMARY KEY (id),
            CONSTRAINT uq_mission_events_tenant_mission_id UNIQUE (tenant_id, mission_id, id),
            CONSTRAINT uq_mission_events_sequence UNIQUE (mission_id, sequence),
            CONSTRAINT uq_mission_events_operation UNIQUE (mission_id, operation_id),
            CONSTRAINT fk_mission_events_version FOREIGN KEY(tenant_id, mission_id, plan_version) REFERENCES missions.mission_versions (tenant_id, mission_id, version),
            CONSTRAINT fk_mission_events_previous FOREIGN KEY(tenant_id, mission_id, previous_event_id) REFERENCES missions.mission_events (tenant_id, mission_id, id),
            CONSTRAINT fk_mission_events_checkpoint FOREIGN KEY(tenant_id, mission_id, checkpoint_id) REFERENCES missions.checkpoints (tenant_id, mission_id, id),
            CONSTRAINT ck_mission_events_sequence CHECK (sequence > 0),
            CONSTRAINT ck_mission_events_chain CHECK ((sequence = 1 AND previous_event_id IS NULL AND previous_state IS NULL) OR (sequence > 1 AND previous_event_id IS NOT NULL AND previous_state IS NOT NULL)),
            CONSTRAINT ck_mission_events_state CHECK (state IN ('PROPOSED', 'ELIGIBILITY_CHECK', 'REJECTED', 'NEEDS_EVIDENCE', 'APPROVED', 'RESERVING', 'PLANNING', 'WAITING_INPUT', 'EXECUTING', 'VERIFYING', 'BLOCKED', 'TIMED_OUT', 'REPAIRING', 'READY_TO_DELIVER', 'FAILED', 'WAITING_APPROVAL', 'DELIVERING', 'EXPIRED', 'PENDING_OUTCOME', 'COMPLETED_WITHOUT_OUTCOME', 'FAILED_DELIVERY', 'OUTCOME_VERIFIED', 'OUTCOME_INCONCLUSIVE', 'OUTCOME_NEGATIVE', 'CANCEL_REQUESTED', 'COMPENSATING', 'CANCELLED') AND (previous_state IS NULL OR previous_state IN ('PROPOSED', 'ELIGIBILITY_CHECK', 'REJECTED', 'NEEDS_EVIDENCE', 'APPROVED', 'RESERVING', 'PLANNING', 'WAITING_INPUT', 'EXECUTING', 'VERIFYING', 'BLOCKED', 'TIMED_OUT', 'REPAIRING', 'READY_TO_DELIVER', 'FAILED', 'WAITING_APPROVAL', 'DELIVERING', 'EXPIRED', 'PENDING_OUTCOME', 'COMPLETED_WITHOUT_OUTCOME', 'FAILED_DELIVERY', 'OUTCOME_VERIFIED', 'OUTCOME_INCONCLUSIVE', 'OUTCOME_NEGATIVE', 'CANCEL_REQUESTED', 'COMPENSATING', 'CANCELLED'))),
            CONSTRAINT ck_mission_events_actor CHECK (actor_type IN ('human_user','service_worker')),
            CONSTRAINT ck_mission_events_input_digest CHECK (input_digest ~ '^sha256:[0-9a-f]{64}$'),
            CONSTRAINT ck_mission_events_payload_digest CHECK (payload_digest ~ '^sha256:[0-9a-f]{64}$'),
            CONSTRAINT ck_mission_events_gate_digest CHECK (gate_digest ~ '^sha256:[0-9a-f]{64}$'),
            CONSTRAINT ck_mission_events_evidence_digest CHECK (evidence_digest ~ '^sha256:[0-9a-f]{64}$'),
            CONSTRAINT ck_mission_events_artifact_digest CHECK (artifact_digest IS NULL OR artifact_digest ~ '^sha256:[0-9a-f]{64}$'),
            CONSTRAINT ck_mission_events_spec_digest CHECK (spec_digest ~ '^sha256:[0-9a-f]{64}$'),
            CONSTRAINT ck_mission_events_warrant_digest CHECK (warrant_digest IS NULL OR warrant_digest ~ '^sha256:[0-9a-f]{64}$'),
            CONSTRAINT ck_mission_events_verification_digest CHECK (verification_digest IS NULL OR verification_digest ~ '^sha256:[0-9a-f]{64}$'),
            CONSTRAINT ck_mission_events_repair_failure_signature CHECK (repair_failure_signature IS NULL OR repair_failure_signature ~ '^sha256:[0-9a-f]{64}$')
        )
    """)
    op.execute("""
        ALTER TABLE missions.missions ADD CONSTRAINT fk_missions_current_version FOREIGN KEY(tenant_id, id, current_plan_version) REFERENCES missions.mission_versions (tenant_id, mission_id, version) DEFERRABLE INITIALLY DEFERRED
    """)
    op.execute("""
        CREATE INDEX ix_missions_goal_state ON missions.missions (tenant_id, goal_id, state)
    """)
    op.execute("""
        CREATE INDEX ix_checkpoints_tenant_mission_sequence ON missions.checkpoints (tenant_id, mission_id, sequence)
    """)
    op.execute("""
        CREATE INDEX ix_mission_events_tenant_mission_sequence ON missions.mission_events (tenant_id, mission_id, sequence)
    """)
    # History is insert-only during normal operation. Administrative retention
    # deletion remains a separate, privileged database operation.
    op.execute("""
        CREATE FUNCTION missions.reject_history_update() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'mission history records are immutable'
                USING ERRCODE = '55000';
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER mission_versions_immutable BEFORE UPDATE ON missions.mission_versions
        FOR EACH ROW EXECUTE FUNCTION missions.reject_history_update()
    """)
    op.execute("""
        CREATE TRIGGER mission_events_immutable BEFORE UPDATE ON missions.mission_events
        FOR EACH ROW EXECUTE FUNCTION missions.reject_history_update()
    """)
    op.execute("""
        CREATE TRIGGER mission_checkpoints_immutable BEFORE UPDATE ON missions.checkpoints
        FOR EACH ROW EXECUTE FUNCTION missions.reject_history_update()
    """)


def downgrade() -> None:
    op.execute("ALTER TABLE missions.missions DROP CONSTRAINT fk_missions_current_version")
    op.execute("DROP TABLE missions.mission_events")
    op.execute("DROP TABLE missions.checkpoints")
    op.execute("DROP TABLE missions.mission_versions")
    op.execute("DROP TABLE missions.missions")
    op.execute("DROP FUNCTION missions.reject_history_update()")
