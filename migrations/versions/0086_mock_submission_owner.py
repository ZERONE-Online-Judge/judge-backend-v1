"""Keep mock authors separate from later judging requesters."""
from alembic import op
import sqlalchemy as sa

revision = "0086_mock_submission_owner"
down_revision = "0085_current_language_default"
branch_labels = depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if "mock_owner_account_id" not in {c["name"] for c in inspector.get_columns("submissions")}:
        op.add_column("submissions", sa.Column("mock_owner_account_id", sa.String(64), nullable=True))
    # Historical judging actors do not prove who originally wrote a submission.
    # Existing rows deliberately remain unowned rather than guessing an author.
    op.execute("CREATE INDEX IF NOT EXISTS idx_submissions_mock_owner ON submissions "
               "(mock_owner_account_id, contest_id, submitted_at DESC, submission_id DESC)")


def downgrade():
    op.drop_index("idx_submissions_mock_owner", table_name="submissions")
    op.drop_column("submissions", "mock_owner_account_id")
