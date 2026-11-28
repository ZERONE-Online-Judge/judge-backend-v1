"""Add optional contest organizer and sponsor names."""
from alembic import op
import sqlalchemy as sa

revision = "0071_contest_affiliations"
down_revision = "0070_contest_overview_format"
branch_labels = depends_on = None


def upgrade():
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("contests")}
    for field in ("organizer_name", "sponsor_name"):
        if field not in columns:
            op.add_column("contests", sa.Column(field, sa.String(255), nullable=False, server_default=""))


def downgrade():
    op.drop_column("contests", "sponsor_name")
    op.drop_column("contests", "organizer_name")
