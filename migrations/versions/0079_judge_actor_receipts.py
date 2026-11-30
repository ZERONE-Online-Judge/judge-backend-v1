"""Capture stable requesters without changing submissions or job attempts."""

from alembic import op
import sqlalchemy as sa


revision = "0079_judge_actor_receipts"
down_revision = "0078_contest_invite_times"
branch_labels = depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    for table, columns in (
        ("judge_jobs", (("actor_receipt_id", 36),)),
        ("verification_tasks", (("requester_account_id", 64),)),
    ):
        existing = {column["name"] for column in inspector.get_columns(table)}
        for name, length in columns:
            if name not in existing:
                op.add_column(table, sa.Column(name, sa.String(length), nullable=True))
    if not inspector.has_table("judge_job_actor_receipts"):
        op.create_table(
            "judge_job_actor_receipts",
            sa.Column("receipt_id", sa.String(36), primary_key=True),
            sa.Column("judge_job_id", sa.String(36), sa.ForeignKey("judge_jobs.judge_job_id", ondelete="CASCADE"), nullable=False),
            sa.Column("account_id", sa.String(64), nullable=True),
        )
        op.create_index("ix_judge_job_actor_receipts_judge_job_id", "judge_job_actor_receipts", ["judge_job_id"])


def downgrade():
    op.drop_table("judge_job_actor_receipts")
    op.drop_column("verification_tasks", "requester_account_id")
    op.drop_column("judge_jobs", "actor_receipt_id")
