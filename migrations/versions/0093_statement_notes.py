"""Private annotations, never shared between participants on a team."""
import sqlalchemy as sa
from alembic import op

revision = "0093_statement_notes"
down_revision = "0092_certification_events"
branch_labels = depends_on = None


def upgrade():
    if not sa.inspect(op.get_bind()).has_table("statement_notes"):
        op.create_table(
            "statement_notes",
            sa.Column("account_id", sa.String(64), primary_key=True),
            sa.Column("problem_id", sa.String(36), sa.ForeignKey("problems.problem_id", ondelete="CASCADE"), primary_key=True),
            sa.Column("locale", sa.String(100), primary_key=True),
            sa.Column("revision", sa.BigInteger(), nullable=False),
            sa.Column("entries", sa.JSON(), nullable=False),
        )


def downgrade():
    op.drop_table("statement_notes")
