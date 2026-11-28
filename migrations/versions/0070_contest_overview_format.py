"""Keep legacy contest introductions in Markdown."""
from alembic import op
import sqlalchemy as sa

revision = "0070_contest_overview_format"
down_revision = "0069_contest_staff_credits"
branch_labels = depends_on = None


def upgrade():
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("contests")}
    if "overview_format" not in columns:
        op.add_column("contests", sa.Column(
            "overview_format", sa.String(16), nullable=False, server_default="markdown",
        ))


def downgrade():
    op.drop_column("contests", "overview_format")
