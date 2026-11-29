"""Persist the Contest outbox for Core Judge."""
from alembic import op
import sqlalchemy as sa

revision = "0075_core_judge_dispatch"
down_revision = "0074_shared_mail_delivery"
branch_labels = depends_on = None


def upgrade():
    if not sa.inspect(op.get_bind()).has_table("core_judge_dispatches"):
        op.create_table(
            "core_judge_dispatches",
            sa.Column("dispatch_id", sa.String(64), primary_key=True),
            sa.Column("job_id", sa.String(36), nullable=False),
            sa.Column("lease_token", sa.String(64), nullable=False),
            sa.Column("assignment", sa.JSON(), nullable=False),
            sa.Column("queue", sa.String(8), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_core_judge_dispatches_job_id", "core_judge_dispatches", ["job_id"])
        op.create_index("ix_core_judge_dispatches_created_at", "core_judge_dispatches", ["created_at"])


def downgrade():
    op.drop_table("core_judge_dispatches")
