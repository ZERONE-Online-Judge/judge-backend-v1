"""Persist private contest certification checks independently of public settings."""

import sqlalchemy as sa
from alembic import op

revision = "0091_contest_certification"
down_revision = "0090_notice_pins"
branch_labels = depends_on = None


def upgrade():
    if not sa.inspect(op.get_bind()).has_table("contest_certifications"):
        op.create_table(
            "contest_certifications",
            sa.Column(
                "contest_id",
                sa.String(36),
                sa.ForeignKey("contests.contest_id", ondelete="CASCADE"),
                primary_key=True,
            ),
            sa.Column("revision", sa.Integer(), nullable=False),
            sa.Column("checklist", sa.JSON(), nullable=False),
            sa.Column("snapshot", sa.JSON(), nullable=False),
            sa.Column("updated_by", sa.String(120), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("certified_at", sa.DateTime(timezone=True), nullable=True),
        )


def downgrade():
    op.drop_table("contest_certifications")
