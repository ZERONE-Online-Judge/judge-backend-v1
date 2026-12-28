"""Keep the original public author and an independent ordering for pinned notices."""
from alembic import op
import sqlalchemy as sa

revision = "0090_notice_pins"
down_revision = "0089_notice_content"
branch_labels = depends_on = None


def upgrade():
    existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("service_notices")}
    for name, kind in (("author_handle", sa.String(24)), ("pin_order", sa.Integer())):
        if name not in existing:
            op.add_column("service_notices", sa.Column(name, kind, nullable=True))


def downgrade():
    op.drop_column("service_notices", "pin_order")
    op.drop_column("service_notices", "author_handle")
