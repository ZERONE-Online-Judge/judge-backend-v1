"""Link original applications and durably dispatch certification changes."""

import sqlalchemy as sa
from alembic import op

revision = "0092_certification_events"
down_revision = "0091_contest_certification"
branch_labels = depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if not any(col["name"] == "inquiry_id" for col in inspector.get_columns("contest_certifications")):
        op.add_column("contest_certifications", sa.Column("inquiry_id", sa.String(36)))
        op.create_index(
            "ix_contest_certifications_inquiry_id", "contest_certifications", ["inquiry_id"], unique=True
        )
    if not inspector.has_table("certification_events"):
        op.create_table(
            "certification_events",
            sa.Column("event_id", sa.String(36), primary_key=True),
            sa.Column(
                "contest_id",
                sa.String(36),
                sa.ForeignKey("contests.contest_id", ondelete="CASCADE"),
                nullable=False,
                index=True,
            ),
            sa.Column("kind", sa.String(24), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("retry_at", sa.DateTime(timezone=True), nullable=True, index=True),
        )


def downgrade():
    op.drop_table("certification_events")
    op.drop_index("ix_contest_certifications_inquiry_id", "contest_certifications")
    op.drop_column("contest_certifications", "inquiry_id")
