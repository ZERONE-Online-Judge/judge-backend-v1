from types import SimpleNamespace
from uuid import uuid4
import gzip
import hashlib
import pytest

from app.orm_models import EditorJudgeRunRow as Run
from app.services import editor_judging as judging
from app.services.storage import object_storage
from tests.test_editor_judging import database, submit, snapshot, node, claim, report, client, headers


def test_repeated_large_blob_is_not_decoded_per_testcase_for_optional_bundle():
    class MustNotDecode(bytes):
        def decode(self, *args, **kwargs):
            raise AssertionError("Large repeated blob was decoded for bundling")
    content = {"input": MustNotDecode(b"x" * 1024**2), "answer": b"42\n"}
    cases = [SimpleNamespace(index=i, input_sha="input", answer_sha="answer") for i in range(1, 1001)]
    assert judging.optional_testcase_bundle(cases, content) is None


@pytest.mark.parametrize("disable_after_create", [False, True])
def test_omitted_bundle_preserves_claim_and_remaining_cases(database, monkeypatch, disable_after_create):
    if not disable_after_create:
        monkeypatch.setattr(judging, "MAX_BUNDLE_BYTES", 1)
    response = submit(snapshot())
    assert response.status_code == 202, response.text
    parent = response.json()["data"]["id"]
    node_id = node()
    first = claim(node_id)[0]
    assert ("bundle_url" in first) == disable_after_create
    assert len(first["testcases"]) == 2
    assert all(case["input_url"] and case["output_url"] for case in first["testcases"])
    monkeypatch.setattr(judging, "MAX_BUNDLE_BYTES", 1)
    assert report(parent, first["lease_token"], final_status="wrong_answer", failed_testcase_order=2).status_code == 200
    path = f"/api/editor/judge/runs/{parent}/remaining?operation_id={uuid4().hex}"
    response = client.post(path, headers=headers("POST", path))
    assert response.status_code == 202, response.text
    child = response.json()["data"]["id"]
    remaining = claim(node_id)[0]
    assert remaining["judge_job_id"] == child
    assert "bundle_url" not in remaining
    assert [case["display_order"] for case in remaining["testcases"]] == [7]
    assert remaining["testcases"][0]["input_url"] and remaining["testcases"][0]["output_url"]
    with database() as db:
        original, variant = db.get(Run, parent), db.get(Run, child)
        assert original.testcase_count == 2 and variant.testcase_count == 1
        assert (original.payload["base_bundle_key"] is not None) == disable_after_create
        assert variant.payload["bundle_key"] is None
        assert None not in original.storage_keys and variant.storage_keys == []
    assert report(child, remaining["lease_token"]).status_code == 200


def test_stored_legacy_bundle_decompression_is_bounded(database, monkeypatch):
    monkeypatch.setattr(judging, "MAX_BUNDLE_BYTES", 4096)
    object_storage.write_bytes("synthetic-large-bundle", gzip.compress(b" " * 1024**2))
    monkeypatch.setattr(object_storage, "read_bytes", lambda _: pytest.fail("Unbounded object read"))
    assert judging.small_stored_bundle("synthetic-large-bundle") is None


@pytest.mark.parametrize("side", ["input", "answer"])
def test_binary_editor_snapshot_preserves_raw_object_fallback(database, side):
    raw = b"\x00\xff\r\n42\n"
    digest = hashlib.sha256(raw).hexdigest()
    def binary(manifest, files):
        case = manifest["testcases"][0]
        previous = case[side + "_sha"]
        case[side + "_sha"] = digest
        del files["blobs/" + previous]
        files["blobs/" + digest] = raw
    response = submit(snapshot(change=binary))
    assert response.status_code == 202, response.text
    identifier = response.json()["data"]["id"]
    with database() as db:
        row = db.get(Run, identifier)
        assert row.payload["bundle_key"] is None
        case = next(case for case in row.payload["testcases"] if case["display_order"] == 2)
        key = case["input_storage_key" if side == "input" else "output_storage_key"]
        assert object_storage.read_bytes(key) == raw
    assignment = claim(node())[0]
    assert "bundle_url" not in assignment
    assert all(case["input_url"] and case["output_url"] for case in assignment["testcases"])
