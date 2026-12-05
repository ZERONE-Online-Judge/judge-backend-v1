"""Use the current catalog for future problems without widening stored rules."""
import json

from alembic import op
import sqlalchemy as sa

revision = "0085_current_language_default"
down_revision = "0084_submission_catalog"
branch_labels = depends_on = None

# Freeze this release's historical DDL. Later catalogs need a new migration;
# replaying 0085 must not silently inherit a future runtime's language list.
RELEASE_LANGUAGES = (
    "c99", "c11", "c17", "cpp14", "cpp17", "cpp20", "cpp23",
    "python311", "python313", "python314", "pypy3", "java8", "java17",
    "java21", "java25", "kotlin", "kotlin24", "javascript", "typescript",
    "csharp", "go", "rust2024",
)


def upgrade():
    if op.get_bind().dialect.name == "postgresql":
        languages = json.dumps(list(RELEASE_LANGUAGES)).replace("'", "''")
        op.alter_column("problems", "allowed_languages", existing_type=sa.JSON(),
                        server_default=sa.text("'" + languages + "'"))


def downgrade():
    # Retired catalog defaults must not be restored automatically. Existing
    # explicit per-problem and contest language policies were never modified.
    pass
