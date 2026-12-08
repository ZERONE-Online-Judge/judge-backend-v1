import importlib.util
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text


def test_existing_contests_keep_all_tools_enabled_and_upgrade_is_repeatable():
    path = Path(__file__).resolve().parents[1] / "migrations/versions/0087_contest_editor_tools.py"
    spec = importlib.util.spec_from_file_location("editor_tools_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE contests (contest_id TEXT PRIMARY KEY)"))
        connection.execute(text("INSERT INTO contests (contest_id) VALUES ('existing')"))
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            migration.upgrade()
        row = connection.execute(text("SELECT lsp_enabled, basic_io_template_enabled, fast_io_template_enabled FROM contests")).one()
        assert tuple(row) == (1, 1, 1)
        connection.execute(text("UPDATE contests SET lsp_enabled=0"))
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
        assert connection.execute(text("SELECT lsp_enabled FROM contests")).scalar_one() == 0
