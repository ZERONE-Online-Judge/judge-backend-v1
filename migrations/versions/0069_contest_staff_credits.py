"""Allow opt-in publication of contest staff credits."""
from alembic import op
import sqlalchemy as sa

revision = "0069_contest_staff_credits"
down_revision = "0068_judging_progress_phase"
branch_labels = depends_on = None

FIELDS = ("show_staff_credits_before_end", "show_staff_credits_after_end")


def upgrade():
    existing = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("contests")}
    for field in FIELDS:
        if field not in existing:
            op.add_column("contests", sa.Column(field, sa.Boolean(), nullable=False, server_default=sa.true()))


def downgrade():
    for field in reversed(FIELDS):
        op.drop_column("contests", field)
