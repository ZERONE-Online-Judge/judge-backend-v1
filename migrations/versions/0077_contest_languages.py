"""Add an optional contest-wide submission language policy."""

from alembic import op
import sqlalchemy as sa


revision = "0077_contest_languages"
down_revision = "0076_bundle_warm_keys"
branch_labels = depends_on = None


def upgrade():
    if "allowed_languages" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("contests")}:
        op.add_column("contests", sa.Column("allowed_languages", sa.JSON(), nullable=True))


def downgrade():
    op.drop_column("contests", "allowed_languages")
