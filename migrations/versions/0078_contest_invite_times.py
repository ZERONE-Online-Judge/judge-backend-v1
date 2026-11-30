"""Record when recipients were first granted current contest access."""

from alembic import op
import sqlalchemy as sa


revision = "0078_contest_invite_times"
down_revision = "0077_contest_languages"
branch_labels = depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if "invited_at" not in {column["name"] for column in inspector.get_columns("team_members")}:
        op.add_column("team_members", sa.Column("invited_at", sa.DateTime(timezone=True), nullable=True))
    if "contest_invited_at" not in {column["name"] for column in inspector.get_columns("staff_accounts")}:
        op.add_column("staff_accounts", sa.Column("contest_invited_at", sa.JSON(), server_default="{}", nullable=False))


def downgrade():
    op.drop_column("staff_accounts", "contest_invited_at")
    op.drop_column("team_members", "invited_at")
