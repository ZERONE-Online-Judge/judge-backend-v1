"""Link Contest sessions to their authoritative SSO session."""

from alembic import op
import sqlalchemy as sa


revision = "0073_sso_session_links"
down_revision = "0072_problems_identity"
branch_labels = depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    for table in ("general_sessions", "team_sessions"):
        index = f"ix_{table}_sso_session_id"
        if "sso_session_id" not in {column["name"] for column in inspector.get_columns(table)}:
            op.add_column(table, sa.Column("sso_session_id", sa.String(64), nullable=True))
        if index not in {value["name"] for value in inspector.get_indexes(table)}:
            op.create_index(index, table, ["sso_session_id"])


def downgrade():
    for table in ("team_sessions", "general_sessions"):
        op.drop_index(f"ix_{table}_sso_session_id", table_name=table)
        op.drop_column(table, "sso_session_id")
