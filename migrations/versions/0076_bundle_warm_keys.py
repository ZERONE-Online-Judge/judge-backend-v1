"""Deduplicate demand-driven bundle preparation by version."""

from alembic import op
import sqlalchemy as sa


revision = "0076_bundle_warm_keys"
down_revision = "0075_core_judge_dispatch"
branch_labels = depends_on = None


def upgrade():
    if "bundle_storage_key" not in {
        column["name"] for column in sa.inspect(op.get_bind()).get_columns("bundle_warm_queue")
    }:
        op.add_column("bundle_warm_queue", sa.Column("bundle_storage_key", sa.String(512), nullable=True))
        op.create_index("ix_bundle_warm_version", "bundle_warm_queue", ["bundle_storage_key"], unique=True)


def downgrade():
    op.drop_index("ix_bundle_warm_version", table_name="bundle_warm_queue")
    op.drop_column("bundle_warm_queue", "bundle_storage_key")
