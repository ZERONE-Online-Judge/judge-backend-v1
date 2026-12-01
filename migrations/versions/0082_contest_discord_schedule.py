"""Queue and deduplicate Discord contest alerts."""

from alembic import op
import sqlalchemy as sa


revision = "0082_contest_discord_schedule"
down_revision = "0081_test_discord_webhooks"
branch_labels = depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    webhook_columns = {column["name"] for column in inspector.get_columns("contest_discord_webhooks")}
    if "alerts_enabled_at" not in webhook_columns:
        op.add_column("contest_discord_webhooks", sa.Column("alerts_enabled_at", sa.DateTime(timezone=True)))
    op.execute(sa.text("UPDATE contest_discord_webhooks SET alerts_enabled_at = CURRENT_TIMESTAMP WHERE alerts_enabled_at IS NULL"))

    if not inspector.has_table("contest_discord_events"):
        op.create_table(
            "contest_discord_events",
            sa.Column("webhook_id", sa.String(36), sa.ForeignKey("contest_discord_webhooks.webhook_id", ondelete="CASCADE"), primary_key=True),
            sa.Column("webhook_generation", sa.String(36), primary_key=True),
            sa.Column("event_key", sa.String(48), primary_key=True),
            sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("next_attempt_at", sa.DateTime(timezone=True)),
            sa.Column("attempts", sa.Integer(), nullable=False),
            sa.Column("lease_id", sa.String(36)),
        )
        op.create_index("ix_contest_discord_events_due", "contest_discord_events", ["next_attempt_at", "due_at"])
        op.create_index("ix_contest_discord_events_expiry", "contest_discord_events", ["expires_at"])


def downgrade():
    op.drop_table("contest_discord_events")
    op.drop_column("contest_discord_webhooks", "alerts_enabled_at")
