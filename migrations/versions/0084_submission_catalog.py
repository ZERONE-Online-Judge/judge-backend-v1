"""Freeze previous submissions and version the execution catalog."""
from alembic import op

revision = "0084_submission_catalog"
down_revision = "0083_participant_problem_limits"
branch_labels = depends_on = None


def upgrade():
    from app.catalog_migration import migrate
    migrate(op.get_bind())


def downgrade():
    # Runtime histories and immutable provenance must never be relabeled back.
    pass
