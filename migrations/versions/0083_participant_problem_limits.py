"""Add independent problem restrictions to contest teams and members."""

from alembic import op
import sqlalchemy as sa


revision = "0083_participant_problem_limits"
down_revision = "0082_contest_discord_schedule"
branch_labels = depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    for table in ("participant_teams", "team_members"):
        if not any(column["name"] == "problem_restriction" for column in inspector.get_columns(table)):
            op.add_column(table, sa.Column("problem_restriction", sa.String(24), nullable=False, server_default="none"))


def downgrade():
    for table in ("participant_teams", "team_members"):
        op.drop_column(table, "problem_restriction")
