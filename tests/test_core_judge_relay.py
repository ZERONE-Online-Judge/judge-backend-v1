"""Contest owns its score and staged-rejudge state after Core execution."""

import base64
import hashlib
import json
import ssl

import certifi
import httpx
import pytest
from pydantic import SecretStr, ValidationError

from app.models import StaffAccount
from app.orm_models import VerificationExecutionRow
from app.services import rejudging
from app.services.storage import object_storage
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


@pytest.mark.parametrize("changed_metrics", [False, True])
def test_core_verification_progress_merges_only_matching_terminal_output(context, bridge, caplog, changed_metrics):
    fake, client = bridge
    store.update_contest_settings(context.cid, scoring_mode="icpc")
    source = "int main(){}"
    payload = source.encode()
    key = f"contests/{context.cid}/problems/{context.pid}/verification-solutions/accepted/reference.cpp"
    object_storage.write_bytes(key, payload)
    asset = store.create_problem_asset(context.cid, context.pid, "reference.cpp", key, "text/plain", len(payload), hashlib.sha256(payload).hexdigest())
    submission = store.create_operator_test_submission(context.cid, context.pid, "cpp17", source, verification_asset_id=asset.asset_id)
    node = relay.register(SECRET)
    relay.persist_claims(node, SECRET, 4)
    [entry] = relay.pending()
    relay.reconcile(node, SECRET, entry, client)
    job_id = entry.dispatch_id
    assert fake.assignments[job_id]["required_capabilities"] == ["zoj-judge-full-v1"]

    progress_case = {"index": 1, "final_status": "accepted", "runtime_ms": 5, "memory_kb": 150, "output_total_bytes": 2}
    fake.jobs[job_id] = {"status": "judging", "testcase_results": [progress_case], "progress_current": 1, "progress_total": 2}
    relay.reconcile(node, SECRET, entry, client)
    with context.sessions() as db:
        saved = db.get(VerificationExecutionRow, submission.submission_id)
        assert saved.summary["completed"] == 1 and not saved.results[0]["output_available"]

    output = b"1\n"
    full_case = {**progress_case, "output_base64": base64.b64encode(output).decode()}
    if changed_metrics:
        full_case["runtime_ms"] += 1
    fake.jobs[job_id] = {"status": "completed", "result": {
        "final_status": "accepted", "testcase_results": [full_case, {**full_case, "index": 2}],
    }}
    relay.reconcile(node, SECRET, entry, client)
    assert relay.pending() == []
    reported = store.get_submission(submission.submission_id)
    if changed_metrics:
        assert reported.status == "system_error" and reported.progress_current == 1
        assert "testcase_results_invalid: testcase_changed" in caplog.text
        assert full_case["output_base64"] not in caplog.text
        return
    assert reported.status == "accepted" and reported.progress_current == 2 and reported.judge_message is None
    with context.sessions() as db:
        saved = db.get(VerificationExecutionRow, submission.submission_id)
        assert saved.full_suite_complete and all(record["output_available"] for record in saved.results)
        assert [object_storage.read_bytes(key) for key in saved.storage_keys] == [output, output]


def test_core_claim_only_persists_references_and_warms_once(context, bridge, monkeypatch):
    fake, client = bridge
    monkeypatch.setattr(settings, "judge_claim_inline_testcase_max_bytes", 2 * 1024 * 1024)
    for team in (1, 2):
        create(context, team=team, claim=False)
    node = relay.register(SECRET)

    def unexpected(*args, **kwargs):
        pytest.fail("storage consulted while claiming a Core job")

    with monkeypatch.context() as storage_guard:
        for name in ("read_bytes", "size_bytes", "internal_presigned_get_url", "open_reader"):
            storage_guard.setattr(relay.object_storage, name, unexpected)
        relay.persist_claims(node, SECRET, 4)

    entries = relay.pending()
    assert len(entries) == 2
    for entry in entries:
        relay.reconcile(node, SECRET, entry, client)
        job = fake.assignments[entry.dispatch_id]["assignment"]
        assert "bundle_storage_key" not in job and "bundle_url" not in job
        assert all("input_text" not in case and "output_text" not in case for case in job["testcases"])
    assert len(fake.artifacts) == 2
    [(warm_id, contest_id, problem_id, attempts, key)] = store.claim_bundle_warm_jobs()
    assert (contest_id, problem_id, attempts) == (context.cid, context.pid, 1)
    assert store.warm_problem_judge_bundle(contest_id, problem_id, expected_key=key + ".old") is None
    assert store.warm_problem_judge_bundle(contest_id, problem_id, expected_key=key) == key
    store.complete_bundle_warm_job(warm_id)

    create(context, claim=False)
    relay.persist_claims(node, SECRET, 4)
    entry = next(entry for entry in relay.pending() if entry not in entries)
    relay.reconcile(node, SECRET, entry, client)
    bundled = fake.assignments[entry.dispatch_id]["assignment"]
    assert bundled["bundle_url"].startswith("artifact://")
    assert all("input_url" not in case and "output_url" not in case for case in bundled["testcases"])
    assert not store.claim_bundle_warm_jobs()


def test_core_repairs_evicted_artifacts(context, bridge):
    fake, client = bridge
    create(context, claim=False)
    node = relay.register(SECRET)
    relay.persist_claims(node, SECRET, 4)
    [entry] = relay.pending()
    request = client.request
    posts = 0

    def submit(method, path, payload=None, **kwargs):
        nonlocal posts
        if method == "POST" and path == "/jobs":
            posts += 1
            if posts == 1:
                fake.artifacts.clear()
                raise relay.ArtifactMissing("expired", request=httpx.Request("POST", "http://judge.test/jobs"),
                                            response=httpx.Response(409))
        return request(method, path, payload, **kwargs)

    client.request = submit
    relay.reconcile(node, SECRET, entry, client)
    assert not fake.jobs
    relay.reconcile(node, SECRET, entry, client)
    assert posts == 2 and len(fake.artifacts) == 2
    assert fake.jobs[entry.dispatch_id]["status"] == "waiting"


def test_core_concurrent_upload_shares_one_read(bridge, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from io import BytesIO
    from threading import Event

    fake, client = bridge
    fetching = Event()
    release = Event()
    opened = []

    @contextmanager
    def open_reader(key):
        opened.append(key)
        fetching.set()
        assert release.wait(5)
        yield BytesIO(b"same artifact")

    monkeypatch.setattr(relay.object_storage, "open_reader", open_reader)
    checksum = hashlib.sha256(b"same artifact").hexdigest()
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(client.upload, "first/key", checksum)
        assert fetching.wait(5)
        second = pool.submit(client.upload, "second/key", checksum)
        release.set()
        assert first.result(timeout=5) == second.result(timeout=5) == "artifact://" + checksum
    assert opened == ["first/key"]
    assert list(fake.artifacts) == [checksum]
