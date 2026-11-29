"""Contest owns its score and staged-rejudge state after Core execution."""

import hashlib
import json
import ssl

import certifi
import httpx
import pytest
from pydantic import SecretStr, ValidationError

from app.models import StaffAccount
from app.services import rejudging
from app.services.store import store
from app.settings import Settings, settings
from app.workers import core_judge as relay
from tests.test_ioi_subtasks import context, create, ioi_database


SECRET = "private-contest-relay-secret-32chars"
TOKEN = "private-contest-to-core-key-32chars"
ACTOR = StaffAccount(staff_account_id="operator", email="operator@example.com", display_name="Operator")


class CoreFixture:
    def __init__(self):
        self.artifacts = {}
        self.jobs = {}
        self.assignments = {}

    def request(self, request):
        assert request.headers.get("authorization") == "Bearer " + TOKEN
        path = request.url.path.removeprefix("/api/judge/v1/contest")
        assert path != request.url.path
        if path.startswith("/artifacts/"):
            checksum = path.split("/")[-1]
            if request.method == "HEAD":
                return httpx.Response(204 if checksum in self.artifacts else 404)
            assert request.method == "PUT"
            self.artifacts[checksum] = request.read()
            assert hashlib.sha256(self.artifacts[checksum]).hexdigest() == checksum
            return httpx.Response(200, json={"data": {"sha256": checksum}})
        if request.method == "POST" and path == "/jobs":
            body = json.loads(request.read())
            self.assignments[body["id"]] = body
            self.jobs[body["id"]] = {"status": "waiting"}
            return httpx.Response(202, json={"data": self.jobs[body["id"]]})
        job_id = path.split("/")[-1]
        if request.method == "DELETE" and job_id in self.jobs:
            self.jobs[job_id] = {"status": "cancelled"}
        if job_id not in self.jobs:
            return httpx.Response(404)
        return httpx.Response(200, json={"data": self.jobs[job_id]})


@pytest.fixture
def bridge(monkeypatch):
    monkeypatch.setattr(settings, "core_judge_api_url", "http://judge.test/api")
    monkeypatch.setattr(settings, "core_judge_token", SecretStr(TOKEN))
    monkeypatch.setattr(settings, "core_judge_worker_secret", SecretStr(SECRET))
    monkeypatch.setattr(settings, "judge_claim_inline_testcase_max_bytes", 0)
    fake = CoreFixture()
    with httpx.Client(transport=httpx.MockTransport(fake.request)) as transport:
        yield fake, relay.JudgeClient(transport)


def test_core_judge_settings_reject_partial_and_invalid_settings():
    with pytest.raises(ValidationError):
        Settings(core_judge_api_url="https://judge.zoj.kr/api")
    with pytest.raises(ValidationError):
        Settings(app_env="production", core_judge_api_url="http://judge.zoj.kr/api",
                 core_judge_token=TOKEN, core_judge_worker_secret=SECRET)
    assert Settings(core_judge_api_url="https://judge.zoj.kr/api", core_judge_token=TOKEN,
                    core_judge_worker_secret=SECRET).core_judge_enabled


def test_core_judge_trusts_the_configured_ca_and_verifies_hostname(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "core_judge_ca_file", None)
    assert relay._tls_verification() is True

    monkeypatch.setattr(settings, "core_judge_ca_file", certifi.where())
    context = relay._tls_verification()
    assert isinstance(context, ssl.SSLContext)
    assert context.check_hostname
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.cert_store_stats()["x509_ca"] > 0

    monkeypatch.setattr(settings, "core_judge_ca_file", str(tmp_path / "missing.crt"))
    with pytest.raises(FileNotFoundError):
        relay._tls_verification()


def test_contest_core_scores_testcases_and_preserves_staged_rejudge(context, bridge):
    fake, client = bridge
    sid, _ = create(context, claim=False)
    node = relay.register(SECRET)
    relay.persist_claims(node, SECRET, 4)
    [entry] = relay.pending()
    relay.reconcile(node, SECRET, entry, client)
    job_id = entry.dispatch_id
    submitted = fake.assignments[job_id]
    assert submitted["queue"] == "normal"
    assert "zoj-judge-subtasks-v1" in submitted["required_capabilities"]
    assert set(fake.artifacts.values()) == {b"1\n", b"2\n"}
    assert all(item["input_url"].startswith("artifact://") for item in submitted["assignment"]["testcases"])
    assert "file://" not in json.dumps(submitted)
    partial = {"index": 1, "final_status": "accepted"}
    fake.jobs[job_id] = {"status": "judging", "testcase_results": [partial], "progress_current": 1, "progress_total": 2}
    relay.reconcile(node, SECRET, entry, client)
    assert store.get_submission(sid).progress_current == 1
    fake.jobs[job_id] = {"status": "completed", "result": {"final_status": "wrong_answer", "failed_testcase_order": 2,
                 "testcase_results": [partial, {"index": 2, "final_status": "wrong_answer"}]}}
    relay.reconcile(node, SECRET, entry, client)
    assert store.get_submission(sid).score == 30
    assert relay.pending() == []

    batch = rejudging.create(store, context.cid, reason="Fixture rejudge", actor=ACTOR, submission_id=sid)
    relay.persist_claims(node, SECRET, 4)
    [entry] = relay.pending()
    relay.reconcile(node, SECRET, entry, client)
    assert fake.assignments[entry.dispatch_id]["queue"] == "bulk"
    fake.jobs[entry.dispatch_id] = {"status": "completed", "result": {"final_status": "accepted", "testcase_results": [
        partial, {"index": 2, "final_status": "accepted"},
    ]}}
    relay.reconcile(node, SECRET, entry, client)
    assert store.get_submission(sid).score == 30
    assert rejudging.detail(store, context.cid, batch["rejudging_id"])["status"] == "ready"
    rejudging.decide(store, context.cid, batch["rejudging_id"], "apply", ACTOR)
    assert store.get_submission(sid).score == 100
