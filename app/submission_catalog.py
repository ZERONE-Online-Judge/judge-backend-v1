"""Immutable runtime-generation identity for submission records and retries."""
from .judge_catalog import CATALOG_ID, CATALOG_DIGEST, ACTIVE_LANGUAGES
from app.services.errors import AppError

LEGACY_CATALOG_ID = "legacy-v1"
MESSAGE = "이전 채점 환경의 제출은 기록을 보존하며 재채점할 수 없습니다. 새 언어로 다시 제출해 주세요."


def value(row, name, default=None):
    if hasattr(row, "keys"):
        return row[name] if name in row.keys() else default
    return getattr(row, name, default)


def current(row):
    return (row is not None and value(row, "language_catalog") == CATALOG_ID
            and value(row, "language_catalog_digest") == CATALOG_DIGEST
            and value(row, "language") in ACTIVE_LANGUAGES)


def metadata(row):
    catalog = value(row, "language_catalog") or LEGACY_CATALOG_ID
    allowed = current(row)
    return {"language_catalog": catalog,
            "language_catalog_digest": value(row, "language_catalog_digest"),
            "runtime_profile_id": catalog + ":" + str(value(row, "language", "")),
            "legacy_language": not allowed, "rejudge_allowed": allowed,
            "rejudge_unavailable_reason": None if allowed else "legacy_submission_immutable"}


def require_current(row):
    if not current(row):
        raise AppError(409, "legacy_submission_immutable", MESSAGE)


def wire(language):
    if language not in ACTIVE_LANGUAGES:
        raise ValueError("Unsupported active language")
    return {"catalog_id": CATALOG_ID, "catalog_digest": CATALOG_DIGEST,
            "runtime_profile_id": CATALOG_ID + ":" + language}
