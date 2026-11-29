"""Record one Problems login ID per shared ZOJ account."""

from alembic import op
import sqlalchemy as sa

revision = "0072_problems_identity"
down_revision = "0071_contest_affiliations"
branch_labels = depends_on = None


def upgrade():
    if not sa.inspect(op.get_bind()).has_table("problems_identities"):
        op.create_table(
            "problems_identities",
            sa.Column(
                "account_id",
                sa.String(36),
                sa.ForeignKey("identity_accounts.account_id", ondelete="CASCADE"),
                primary_key=True,
            ),
            sa.Column("handle", sa.String(24), nullable=False, unique=True),
        )


def downgrade():
    op.drop_table("problems_identities")
