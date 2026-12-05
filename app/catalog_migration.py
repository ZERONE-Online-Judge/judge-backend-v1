"""Add runtime provenance while preserving every previous submission receipt."""
from copy import deepcopy
import json
from sqlalchemy import inspect, text
from .judge_catalog import CATALOG_ID, CATALOG_DIGEST, MIGRATION_MAP

CONFIG_ALIASES = MIGRATION_MAP


def mapped_settings(languages, limits=None):
    choices = list(dict.fromkeys(CONFIG_ALIASES.get(item, item) for item in languages)) if languages is not None else None
    values = deepcopy(limits or {})
    for old, new in CONFIG_ALIASES.items():
        if old in values:
            if new not in values:
                values[new] = values[old]
            del values[old]
    return choices, values


def migrate(connection):
    inspector = inspect(connection)
    if "submissions" not in inspector.get_table_names():
        return
    columns = {item["name"] for item in inspector.get_columns("submissions")}
    if "language_catalog" not in columns:
        connection.execute(text("ALTER TABLE submissions ADD COLUMN language_catalog VARCHAR(64) NOT NULL DEFAULT 'legacy-v1'"))
    if "language_catalog_digest" not in columns:
        connection.execute(text("ALTER TABLE submissions ADD COLUMN language_catalog_digest VARCHAR(64)"))
    # Upgrade only current configuration. Historical submissions are never relabeled.
    for table, key in (("contests", "contest_id"), ("problems", "problem_id")):
        if table not in inspector.get_table_names():
            continue
        fields = {item["name"] for item in inspect(connection).get_columns(table)}
        if "allowed_languages" not in fields:
            continue
        has_limits = "language_resource_limits" in fields
        query = f"SELECT {key}, allowed_languages" + (", language_resource_limits" if has_limits else "") + f" FROM {table}"
        for row in connection.execute(text(query)).mappings():
            def decoded(value):
                return json.loads(value) if isinstance(value, str) else value
            original = decoded(row["allowed_languages"])
            old_limits = decoded(row["language_resource_limits"]) if has_limits else {}
            choices, limits = mapped_settings(original, old_limits)
            if choices == original and limits == (old_limits or {}):
                continue
            bind = {"id": row[key], "languages": None if choices is None else json.dumps(choices)}
            cast = "CAST(:languages AS JSON)" if connection.dialect.name == "postgresql" else ":languages"
            updates = "allowed_languages=" + cast
            if has_limits:
                bind["limits"] = json.dumps(limits)
                updates += ",language_resource_limits=" + ("CAST(:limits AS JSON)" if connection.dialect.name == "postgresql" else ":limits")
            connection.execute(text(f"UPDATE {table} SET {updates} WHERE {key}=:id"), bind)
    if "rejudgings" in inspector.get_table_names():
        # An unapplied old candidate must never overwrite a frozen receipt later.
        batches = connection.execute(text("""SELECT DISTINCT b.rejudging_id FROM rejudgings b
            JOIN rejudging_items i ON i.rejudging_id=b.rejudging_id
            JOIN submissions s ON s.submission_id=i.submission_id
            WHERE b.status='pending' AND (s.language_catalog<>:catalog OR s.language_catalog_digest IS NULL OR s.language_catalog_digest<>:digest)"""),
            {"catalog": CATALOG_ID, "digest": CATALOG_DIGEST}).scalars().all()
        for identifier in batches:
            connection.execute(text("UPDATE rejudgings SET status='cancelled' WHERE rejudging_id=:id"), {"id": identifier})
            connection.execute(text("""UPDATE judge_jobs SET status='failed',lease_token=NULL,leased_at=NULL
                WHERE judge_job_id IN (SELECT judge_job_id FROM rejudging_items WHERE rejudging_id=:id) AND status IN ('pending','running')"""), {"id": identifier})
            connection.execute(text("UPDATE rejudging_items SET active_submission_id=NULL WHERE rejudging_id=:id"), {"id": identifier})
    # SQL guards protect late callbacks and accidental bulk writers as well as APIs.
    escaped_catalog = CATALOG_ID.replace("'", "''")
    escaped_digest = CATALOG_DIGEST.replace("'", "''")
    if connection.dialect.name == "sqlite":
        connection.execute(text("DROP TRIGGER IF EXISTS legacy_submission_immutable"))
        connection.execute(text(f"""CREATE TRIGGER legacy_submission_immutable BEFORE UPDATE ON submissions
          WHEN COALESCE(OLD.language_catalog,'')<>'{escaped_catalog}' OR OLD.language_catalog_digest IS NULL OR OLD.language_catalog_digest<>'{escaped_digest}'
          BEGIN SELECT RAISE(ABORT, 'legacy_submission_immutable'); END"""))
    elif connection.dialect.name == "postgresql":
        connection.execute(text(f"""CREATE OR REPLACE FUNCTION protect_legacy_submission() RETURNS trigger AS $$
          BEGIN
            IF OLD.language_catalog IS DISTINCT FROM '{escaped_catalog}' OR OLD.language_catalog_digest IS DISTINCT FROM '{escaped_digest}' THEN
              RAISE EXCEPTION 'legacy_submission_immutable';
            END IF;
            RETURN NEW;
          END; $$ LANGUAGE plpgsql"""))
        connection.execute(text("DROP TRIGGER IF EXISTS legacy_submission_immutable ON submissions"))
        connection.execute(text("CREATE TRIGGER legacy_submission_immutable BEFORE UPDATE ON submissions FOR EACH ROW EXECUTE FUNCTION protect_legacy_submission()"))
