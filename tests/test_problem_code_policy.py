"""New problem codes normalize consistently without breaking old archives."""
import io
import os
from uuid import uuid4

import pytest
from pydantic import SecretStr

os.environ.setdefault("ENABLE_DEMO_SEED", "true")
os.environ.setdefault("ALLOW_EMPTY_OTP", "true")

from app.database import SessionLocal
from app.orm_models import ProblemRow
from app.problem_codes import normalize_problem_code
from app.services.errors import AppError
from app.services.problem_archive import import_archive
from app.services.store import store
from app.settings import settings
from test_editor_bridge import KEY, email_for, export as editor_export, headers, target
from test_problem_archives import client, context, export, mutate_zip, upload


INVALID_CODES = ["", " ", " A", "A ", "A B", "A\n", "A\t", "A-1", "A_1", "A.1", "A/1",
                 "가", "ß", "ı", "é", "Ａ", "A２", "١", "K", "A" * 17]


@pytest.mark.parametrize("code,expected", [
    ("a", "A"), ("a1b2", "A1B2"), ("Z9", "Z9"), ("0123", "0123"),
    ("a" * 16, "A" * 16),
])
def test_normalizes_only_ascii_letters(code, expected):
    assert normalize_problem_code(code) == expected


@pytest.mark.parametrize("code", INVALID_CODES)
def test_rejects_unicode_whitespace_symbols_and_long_codes(code):
    with pytest.raises(AppError) as caught:
        normalize_problem_code(code)
    assert caught.value.status_code == 422
    assert caught.value.code == "validation_error"


def create_payload(c, code):
    return {"division_id": c["division"], "problem_code": code, "title": "Code policy",
            "statement": "", "time_limit_ms": 1000, "memory_limit_mb": 128, "display_order": 1}


def problem_ids(c):
    return {p.problem_id for p in store.problems.values() if p.contest_id == c["cid"]}


def test_operator_create_update_copy_normalize_and_reject_without_writes(context):
    c = context
    base = c["prefix"] + "/problems"
    created = client.post(base, headers=c["owner"], json=create_payload(c, "a1b2"))
    assert created.status_code == 200, created.text
    assert created.json()["data"]["problem_code"] == "A1B2"
    pid = created.json()["data"]["problem_id"]
    updated = client.patch(base + "/" + pid, headers=c["owner"], json={"problem_code": "z9"})
    assert updated.status_code == 200, updated.text
    assert updated.json()["data"]["problem_code"] == "Z9"
    copied = client.post(base + ":copy", headers=c["owner"], json={
        "source_problem_id": c["pid"], "target_division_id": c["division"], "problem_code": "copy1"})
    assert copied.status_code == 200, copied.text
    assert copied.json()["data"]["problem_code"] == "COPY1"
    before = problem_ids(c)
    for code in INVALID_CODES:
        for response in (
            client.post(base, headers=c["owner"], json=create_payload(c, code)),
            client.patch(base + "/" + pid, headers=c["owner"], json={"problem_code": code, "title": "must not save"}),
            client.post(base + ":copy", headers=c["owner"], json={
                "source_problem_id": c["pid"], "target_division_id": c["division"], "problem_code": code}),
        ):
            assert response.status_code == 422, response.text
            assert response.json()["error"]["code"] == "validation_error"
    assert problem_ids(c) == before
    saved = store.problems[pid]
    assert (saved.problem_code, saved.title) == ("Z9", "Code policy")


def test_store_boundaries_reject_invalid_input_even_without_http_validation(context):
    c = context
    before = problem_ids(c)
    for code in INVALID_CODES:
        with pytest.raises(AppError):
            store.create_problem(c["cid"], c["division"], code, "Invalid", "", 1000, 128, {}, 1)
        with pytest.raises(AppError):
            store.update_problem(c["cid"], c["pid"], problem_code=code)
        with pytest.raises(AppError):
            store.copy_problem_to_division(c["cid"], c["pid"], c["division"], problem_code=code)
        with pytest.raises(AppError):
            import_archive(io.BytesIO(b"must not read invalid ZIP"), c["cid"], c["division"], code)
    assert problem_ids(c) == before
    assert store.problems[c["pid"]].problem_code == "A"


def test_legacy_records_remain_readable_and_editable_but_copy_needs_valid_code(context):
    c = context
    with SessionLocal() as db:
        db.get(ProblemRow, c["pid"]).problem_code = "이전-1"
        db.commit()
    listing = client.get(c["prefix"] + "/problems", headers=c["owner"])
    assert listing.status_code == 200, listing.text
    assert next(p for p in listing.json()["data"] if p["problem_id"] == c["pid"])["problem_code"] == "이전-1"
    store.update_problem(c["cid"], c["pid"], title="Legacy still editable")
    with pytest.raises(AppError):
        store.copy_problem_to_division(c["cid"], c["pid"], c["division"])
    copied = store.copy_problem_to_division(c["cid"], c["pid"], c["division"], "new1")
    assert copied.problem_code == "NEW1"
    corrected = store.update_problem(c["cid"], c["pid"], problem_code="fixed1")
    assert corrected.problem_code == "FIXED1"
    # Omitted copy codes inherit the source and still normalize at the boundary.
    with SessionLocal() as db:
        db.get(ProblemRow, c["pid"]).problem_code = "lower2"
        db.commit()
    assert store.copy_problem_to_division(c["cid"], c["pid"], c["division"]).problem_code == "LOWER2"


def test_normalized_duplicates_fail_cleanly(context):
    c = context
    store.create_problem(c["cid"], c["division"], "A1", "Existing", "", 1000, 128, {}, 1)
    base = c["prefix"] + "/problems"
    for response in (
        client.post(base, headers=c["owner"], json=create_payload(c, "a1")),
        client.patch(base + "/" + c["pid"], headers=c["owner"], json={"division_id": c["division"], "problem_code": "a1"}),
        client.post(base + ":copy", headers=c["owner"], json={
            "source_problem_id": c["pid"], "target_division_id": c["division"], "problem_code": "a1"}),
    ):
        assert response.status_code == 422, response.text
    assert len([p for p in store.contest_problems(c["cid"], c["division"]) if p.problem_code == "A1"]) == 1


def test_archive_metadata_stays_readable_while_import_target_is_validated(context):
    c = context
    content = mutate_zip(export(c), lambda manifest, _: manifest["problem"].update(problem_code="옛-번호"))
    inspected = upload(c, content)
    assert inspected.status_code == 200, inspected.text
    result = upload(c, content, "import", code="a1")
    assert result.status_code == 200, result.text
    assert result.json()["data"]["problem_code"] == "A1"
    assert upload(c, content, "import", code="A1").status_code == 409
    before = problem_ids(c)
    for code in INVALID_CODES:
        response = upload(c, content, "import", code=code)
        assert response.status_code == 422, response.text
    assert problem_ids(c) == before


def test_signed_editor_import_normalizes_receipt_and_rejects_invalid_targets(context, monkeypatch):
    c = context
    monkeypatch.setattr(settings, "editor_bridge_secret", SecretStr(KEY))
    content, email, operation = editor_export(c), email_for(c), uuid4().hex
    path = target(c, operation, code="a1")
    result = client.post(path, content=content, headers=headers("POST", path, email, content))
    assert result.status_code == 200, result.text
    assert result.json()["data"]["problem_code"] == "A1"
    path = target(c, operation, code="A1")
    retry = client.post(path, content=content, headers=headers("POST", path, email, content))
    assert retry.status_code == 200, retry.text
    assert retry.json()["data"]["problem_id"] == result.json()["data"]["problem_id"]
    before = problem_ids(c)
    for code in INVALID_CODES:
        path = target(c, code=code)
        response = client.post(path, content=content, headers=headers("POST", path, email, content))
        assert response.status_code == 422, response.text
    assert problem_ids(c) == before
