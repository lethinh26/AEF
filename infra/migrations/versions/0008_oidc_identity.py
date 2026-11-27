"""Bind trusted OIDC issuer/subject pairs to pre-provisioned user accounts."""

from alembic import op

revision = "0008_oidc_identity"
down_revision = "0007_goal_os"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE identity.oidc_identities (
            issuer VARCHAR(512) NOT NULL,
            subject VARCHAR(255) NOT NULL,
            user_id UUID NOT NULL REFERENCES identity.users(id),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (issuer, subject)
        );
    """)
    op.execute("CREATE INDEX ix_oidc_identities_user ON identity.oidc_identities(user_id)")


def downgrade() -> None:
    op.execute("DROP TABLE identity.oidc_identities")
