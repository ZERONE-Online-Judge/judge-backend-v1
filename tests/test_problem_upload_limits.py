import hashlib
from io import BytesIO
from zipfile import ZipFile

import pytest

from test_contest_permissions import client, context
from app.services import upload_limits
from app.services.errors import AppError
from app.services.storage import object_storage
from app.services.store import store
from app.services.testcase_verifier import _write_testcase_for_tooling
from app.services.testcase_zip import staged_testcase_zip


def test_signed_file_upload_checks_declared_and_streamed_sizes(context, monkeypatch):
    c = context
    pid = c["problem"].problem_id
    monkeypatch.setattr(upload_limits, "PROBLEM_FILE_MAX_BYTES", 8)
    monkeypatch.setattr(upload_limits, "STATEMENT_IMAGE_MAX_BYTES", 4)
    headers = c["tokens"]["problem_author"]

    def presign(category, filename):
        response = client.post(
            c["prefix"] + "/storage/presign-upload", headers=headers,
            json={"category": f"problems/{pid}/{category}", "filename": filename},
        )
        assert response.status_code == 200, response.text
        return response.json()["data"]

    testcase = presign("testcases", "limit.out")
    uploaded = client.put(testcase["upload_url"], content=iter((b"1234", b"5678")))
    assert uploaded.status_code == 200
    assert uploaded.json()["data"] == {"storage_key": testcase["storage_key"]}
    assert uploaded.headers["X-Content-SHA256"] == hashlib.sha256(b"12345678").hexdigest()
    assert client.put(testcase["upload_url"], content=b"123456789").status_code == 413
    streamed = client.put(testcase["upload_url"], content=iter((b"1234", b"5678", b"9")))
    assert streamed.status_code == 413
    assert "X-Content-SHA256" not in streamed.headers
    assert object_storage.read_bytes(testcase["storage_key"]) == b"12345678"

    empty = presign("testcases", "empty.out")
    empty_result = client.put(empty["upload_url"], content=b"", headers={"Origin": "http://localhost:5173"})
    assert empty_result.status_code == 200
    assert empty_result.headers["X-Content-SHA256"] == hashlib.sha256(b"").hexdigest()
    assert empty_result.headers["Access-Control-Allow-Origin"] == "http://localhost:5173"
    assert "x-content-sha256" in empty_result.headers["Access-Control-Expose-Headers"].lower()
    assert object_storage.size_bytes(empty["storage_key"]) == 0

    image = presign("editorial-assets", "diagram.PNG")
    assert client.put(image["upload_url"], content=b"1234").status_code == 200
    assert client.put(image["upload_url"], content=b"12345").status_code == 413
    assert object_storage.size_bytes(image["storage_key"]) == 4


def test_registering_existing_objects_checks_real_sizes(context, monkeypatch):
    c = context
    cid, pid = c["cid"], c["problem"].problem_id
    prefix = f"contests/{cid}/problems/{pid}"
    headers = c["tokens"]["problem_author"]
    url = c["prefix"] + f"/problems/{pid}"
    monkeypatch.setattr(upload_limits, "PROBLEM_FILE_MAX_BYTES", 8)
    monkeypatch.setattr(store, "enqueue_bundle_warm", lambda *_: None)

    # Existing keys remain readable even if too large to attach as new data.
    input_key, output_key = f"{prefix}/testcases/parity.in", f"{prefix}/testcases/parity.out"
    object_storage.write_bytes(input_key, b"12345678")
    object_storage.write_bytes(output_key, b"123456789")
    payload = {
        "display_order": 1, "input_storage_key": input_key, "output_storage_key": output_key,
        "input_sha256": hashlib.sha256(b"12345678").hexdigest(),
        "output_sha256": hashlib.sha256(b"123456789").hexdigest(),
    }
    new_set = store.create_testcase_set(cid, pid, False)
    response = client.post(url + f"/testcase-sets/{new_set.testcase_set_id}/testcases", headers=headers, json=payload)
    assert response.status_code == 413, response.text
    assert object_storage.size_bytes(output_key) == 9

    key = f"{prefix}/assets/parity.txt"
    object_storage.write_bytes(key, b"12345678")
    asset = {"original_filename": "parity.txt", "storage_key": key,
             "mime_type": "text/plain", "file_size": 7, "sha256": payload["input_sha256"]}
    response = client.post(url + "/assets", headers=headers, json=asset)
    assert response.status_code == 422 and response.json()["error"]["code"] == "upload_size_mismatch"
    response = client.post(url + "/assets", headers=headers, json={**asset, "file_size": 8})
    assert response.status_code == 200, response.text


def _testcase_zip(input_bytes, output_bytes):
    source = BytesIO()
    with ZipFile(source, "w") as archive:
        archive.writestr("sample/data.in", input_bytes)
        archive.writestr("sample/data.out", output_bytes)
    return source


def test_verified_zip_checks_individual_and_expanded_sizes(monkeypatch):
    monkeypatch.setattr(upload_limits, "PROBLEM_FILE_MAX_BYTES", 8)
    monkeypatch.setattr(upload_limits, "TESTCASE_ZIP_EXPANDED_MAX_BYTES", 15)
    monkeypatch.setattr(object_storage, "write_bytes", lambda *args: pytest.fail("ZIP wrote an in-memory file"))
    with staged_testcase_zip(_testcase_zip(b"12345678", b"1234567"), "parity", "small") as cases:
        assert len(cases) == 1
        assert cases[0].input_sha256 == hashlib.sha256(b"12345678").hexdigest()
        assert object_storage.size_bytes(cases[0].output_storage_key) == 7
    with pytest.raises(AppError) as individual:
        with staged_testcase_zip(_testcase_zip(b"123456789", b"ok"), "parity", "small"):
            pytest.fail("An oversized individual entry was accepted")
    assert individual.value.code == "problem_file_too_large"
    with pytest.raises(AppError) as failed:
        with staged_testcase_zip(_testcase_zip(b"12345678", b"12345678"), "parity", "small"):
            pytest.fail("An oversized expanded archive was accepted")
    assert failed.value.code == "archive_unpacked_too_large"


def test_failed_zip_verification_removes_staged_objects():
    with pytest.raises(ValueError, match="invalid testcase"):
        with staged_testcase_zip(_testcase_zip(b"input", b"output"), "parity", "cleanup") as cases:
            case = cases[0]
            assert object_storage.size_bytes(case.input_storage_key) == 5
            raise ValueError("invalid testcase")
    assert object_storage.size_bytes(case.input_storage_key) is None
    assert object_storage.size_bytes(case.output_storage_key) is None


def test_verifier_streams_raw_hash_and_normalizes_split_bom_and_newlines(monkeypatch, tmp_path):
    monkeypatch.setattr(upload_limits, "MIB", 2)
    monkeypatch.setattr(upload_limits, "PROBLEM_FILE_MAX_BYTES", 12)
    key = "contests/parity/testcases/normalized.in"
    raw = b"\xef\xbb\xbfx\r\n\xea\xb0\x80\ry"
    object_storage.write_bytes(key, raw)
    expected_sha = hashlib.sha256(raw).hexdigest()
    filename = tmp_path / "normalized.in"
    assert _write_testcase_for_tooling(key, filename, expected_sha, "input", enforce_size_limit=True) == expected_sha
    assert filename.read_text(encoding="utf-8") == "x\n가\ny"
    monkeypatch.setattr(upload_limits, "PROBLEM_FILE_MAX_BYTES", len(raw) - 1)
    with pytest.raises(AppError) as failed:
        _write_testcase_for_tooling(key, filename, None, "input", enforce_size_limit=True)
    assert failed.value.code == "problem_file_too_large"
