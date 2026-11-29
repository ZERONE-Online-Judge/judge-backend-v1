"""Track shared delivery handoff without changing local mail log status."""

from alembic import op
import sqlalchemy as sa


revision = "0074_shared_mail_delivery"
down_revision = "0073_sso_session_links"
branch_labels = depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns("mail_queue")}
    if "shared_delivery_check_at" not in columns:
        op.add_column("mail_queue", sa.Column("shared_delivery_check_at", sa.DateTime(timezone=True)))
    if "shared_delivery_accepted" not in columns:
        op.add_column("mail_queue", sa.Column(
            "shared_delivery_accepted", sa.Boolean(), nullable=False, server_default=sa.false(),
        ))
    if "idx_mail_queue_shared_delivery" not in {index["name"] for index in inspector.get_indexes("mail_queue")}:
        op.create_index("idx_mail_queue_shared_delivery", "mail_queue", ["shared_delivery_check_at", "mail_queue_id"])


def downgrade():
    op.drop_index("idx_mail_queue_shared_delivery", table_name="mail_queue")
    op.drop_column("mail_queue", "shared_delivery_accepted")
    op.drop_column("mail_queue", "shared_delivery_check_at")
