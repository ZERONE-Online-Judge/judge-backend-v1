"""Queue contest board question notifications for Discord."""

from alembic import op
import sqlalchemy as sa


revision = "0080_contest_discord_webhooks"
down_revision = "0079_judge_actor_receipts"
branch_labels = depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("contest_discord_webhooks"):
        op.create_table(
            "contest_discord_webhooks",
            sa.Column("webhook_id", sa.String(36), primary_key=True),
            sa.Column("contest_id", sa.String(36), sa.ForeignKey("contests.contest_id", ondelete="CASCADE"), nullable=False),
            sa.Column("name", sa.String(80), nullable=False),
            sa.Column("encrypted_url", sa.Text(), nullable=False),
            sa.Column("endpoint_fingerprint", sa.String(64), nullable=False),
            sa.Column("generation", sa.String(36), nullable=False),
            sa.Column("retry_not_before", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("contest_id", "endpoint_fingerprint", name="uq_contest_discord_webhook_endpoint"),
        )
    if not inspector.has_table("contest_discord_deliveries"):
        op.create_table(
            "contest_discord_deliveries",
            sa.Column("contest_question_id", sa.String(36), sa.ForeignKey("contest_questions.contest_question_id", ondelete="CASCADE"), primary_key=True),
            sa.Column("webhook_id", sa.String(36), sa.ForeignKey("contest_discord_webhooks.webhook_id", ondelete="CASCADE"), primary_key=True),
            sa.Column("webhook_generation", sa.String(36), nullable=False),
            sa.Column("attempts", sa.Integer(), nullable=False),
            sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("lease_id", sa.String(36), nullable=True),
        )
        op.create_index("ix_contest_discord_deliveries_webhook_id", "contest_discord_deliveries", ["webhook_id"])
        op.create_index("ix_contest_discord_deliveries_due", "contest_discord_deliveries", ["next_attempt_at", "contest_question_id", "webhook_id"])


def downgrade():
    op.drop_table("contest_discord_deliveries")
    op.drop_table("contest_discord_webhooks")
