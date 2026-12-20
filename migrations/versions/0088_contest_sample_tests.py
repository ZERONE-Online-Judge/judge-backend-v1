"""Let contest operators turn off sample execution independently of submissions."""
from alembic import op
import sqlalchemy as sa

revision = "0088_contest_sample_tests"
down_revision = "0087_contest_editor_tools"
branch_labels = depends_on = None


def upgrade():
    if not any(c["name"] == "sample_tests_enabled" for c in sa.inspect(op.get_bind()).get_columns("contests")):
        op.add_column("contests", sa.Column("sample_tests_enabled", sa.Boolean(), server_default=sa.true(), nullable=False))


def downgrade():
    op.drop_column("contests", "sample_tests_enabled")
