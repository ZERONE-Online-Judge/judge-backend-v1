"""Configure each contest editor assistance feature independently."""
from alembic import op
import sqlalchemy as sa

revision = "0087_contest_editor_tools"
down_revision = "0086_mock_submission_owner"
branch_labels = depends_on = None
FIELDS = ("lsp_enabled", "basic_io_template_enabled", "fast_io_template_enabled")


def upgrade():
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("contests")}
    for field in FIELDS:
        if field not in columns:
            op.add_column("contests", sa.Column(field, sa.Boolean(), nullable=False, server_default=sa.true()))


def downgrade():
    for field in reversed(FIELDS):
        op.drop_column("contests", field)
