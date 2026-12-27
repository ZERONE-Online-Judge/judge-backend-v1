"""Keep existing notices as literal text and attach published files to their owner."""
from alembic import op
import sqlalchemy as sa

revision = "0089_notice_content"
down_revision = "0088_contest_sample_tests"
branch_labels = depends_on = None


def upgrade():
    existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("service_notices")}
    if "body_format" not in existing:
        op.add_column("service_notices", sa.Column("body_format", sa.String(16), server_default="text", nullable=False))
    if "attachments" not in existing:
        op.add_column("service_notices", sa.Column("attachments", sa.JSON(), server_default="[]", nullable=False))


def downgrade():
    op.drop_column("service_notices", "attachments")
    op.drop_column("service_notices", "body_format")
