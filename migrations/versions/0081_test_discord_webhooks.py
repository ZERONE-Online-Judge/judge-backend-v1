"""Limit consecutive test messages per Discord webhook."""

from alembic import op
import sqlalchemy as sa


revision = "0081_test_discord_webhooks"
down_revision = "0080_contest_discord_webhooks"
branch_labels = depends_on = None


def upgrade():
    columns = sa.inspect(op.get_bind()).get_columns("contest_discord_webhooks")
    if not any(column["name"] == "test_not_before" for column in columns):
        op.add_column("contest_discord_webhooks", sa.Column("test_not_before", sa.DateTime(timezone=True)))


def downgrade():
    op.drop_column("contest_discord_webhooks", "test_not_before")
