import importlib.util
from io import StringIO
import json
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.judge_catalog import ACTIVE_LANGUAGES
from app.orm_models import ProblemRow


def migration():
    path = Path(__file__).parents[1] / "migrations/versions/0085_current_language_default.py"
    spec = importlib.util.spec_from_file_location("current_language_default", path)
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


def fields(identifier):
    return dict(problem_id=identifier, contest_id="contest", division_id="division",
                problem_code=identifier, title="Synthetic", statement="", editorial="",
                time_limit_ms=1000, memory_limit_mb=128, display_order=1)


def test_new_ORM_problems_use_independent_current_catalog_lists():
    engine = create_engine("sqlite://")
    ProblemRow.__table__.create(engine)
    with Session(engine) as db:
        first = ProblemRow(**fields("first"))
        second = ProblemRow(**fields("second"))
        explicit = ProblemRow(**fields("explicit"), allowed_languages=["cpp17"],
                              language_resource_limits={"cpp17": {"time_limit_ms": 500}})
        db.add_all([first, second, explicit])
        db.flush()
        assert first.allowed_languages == second.allowed_languages == list(ACTIVE_LANGUAGES)
        assert first.allowed_languages is not second.allowed_languages
        assert explicit.allowed_languages == ["cpp17"]
        assert explicit.language_resource_limits == {"cpp17": {"time_limit_ms": 500}}


def test_fresh_table_server_default_supports_raw_insert():
    engine = create_engine("sqlite://")
    ProblemRow.__table__.create(engine)
    values = fields("raw")
    values.update(default_statement_language="ko", statement_translations="{}",
                  editorial_translations="{}", language_resource_limits="{}")
    columns = ",".join(values)
    placeholders = ",".join(":" + key for key in values)
    with engine.begin() as db:
        db.execute(text(f"INSERT INTO problems({columns}) VALUES({placeholders})"), values)
        assert json.loads(db.execute(text("SELECT allowed_languages FROM problems")).scalar_one()) == list(ACTIVE_LANGUAGES)


def test_postgres_migration_only_changes_future_column_default():
    output = StringIO()
    context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output})
    with Operations.context(context):
        migration().upgrade()
    sql = output.getvalue()
    assert sql.startswith("ALTER TABLE problems ALTER COLUMN allowed_languages SET DEFAULT")
    assert json.loads(sql.split("DEFAULT '", 1)[1].split("'", 1)[0]) == list(ACTIVE_LANGUAGES)
    assert "UPDATE " not in sql and "contests" not in sql and "submissions" not in sql
    assert migration().down_revision == "0084_submission_catalog"


def test_migration_defaults_are_frozen_when_future_catalog_changes(monkeypatch):
    import app.judge_catalog as catalog
    monkeypatch.setattr(catalog, "ACTIVE_LANGUAGES", ("synthetic-future-language",))
    frozen = migration().RELEASE_LANGUAGES
    assert len(frozen) == 22 and "cpp23" in frozen and "rust2024" in frozen
    assert "synthetic-future-language" not in frozen
