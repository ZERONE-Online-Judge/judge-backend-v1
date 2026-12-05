import hashlib

import pytest
from sqlalchemy import select

from app.orm_models import TestcaseRow as CaseRow
from app.services.storage import object_storage
from app.services.store import store
from app.workers import core_judge as relay
from tests.test_core_judge_relay import context, bridge, ioi_database, SECRET, create


@pytest.mark.parametrize("side", ["input", "output"])
def test_binary_testcase_warm_declines_text_bundle_without_changing_bytes(context, bridge, monkeypatch, side):
    original = b"\x00\xff\r\n42\n"
    key = "synthetic-binary-" + side
    object_storage.write_bytes(key, original)
    with context.sessions() as db:
        case = db.scalar(select(CaseRow).where(CaseRow.testcase_set_id == context.setid,
                                                 CaseRow.display_order == 1))
        setattr(case, side + "_storage_key", key)
        setattr(case, side + "_sha256", hashlib.sha256(original).hexdigest())
        db.commit()
    assert store.warm_problem_judge_bundle(context.cid, context.pid) is None
    assert store.problem_judge_bundle_status(context.cid, context.pid)["status"] == "individual_files"
    with monkeypatch.context() as cached:
        cached.setattr(object_storage, "open_reader", lambda *_: pytest.fail("Binary dataset warmed again"))
        assert store.warm_problem_judge_bundle(context.cid, context.pid) is None
    fake, client = bridge
    create(context, claim=False)
    node = relay.register(SECRET)
    relay.persist_claims(node, SECRET, 4)
    [entry] = relay.pending()
    relay.reconcile(node, SECRET, entry, client)
    assignment = fake.assignments[entry.dispatch_id]["assignment"]
    assert "bundle_url" not in assignment
    assert all(case["input_url"] and case["output_url"] for case in assignment["testcases"])
    assert fake.artifacts[hashlib.sha256(original).hexdigest()] == original
    assert object_storage.read_bytes(key) == original
