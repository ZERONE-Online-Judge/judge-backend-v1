from app.judge_catalog import CATALOG_CAPABILITY
"""Contest owns its score and staged-rejudge state after Core execution."""

import base64
import hashlib
import json
import ssl

import certifi
import httpx
import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy.exc import TimeoutError as DatabasePoolTimeout

from app.models import StaffAccount
from app.orm_models import ContestRow, TeamMemberRow, VerificationExecutionRow
from app.services import rejudging, store as store_service
from app.services.core_judge_actors import resolve_judge_actors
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
        self.cache_lookups = []
        self.source_jobs = {}
        self.detached_results = {}
        self.max_artifact_bytes = None

    def request(self, request):
        assert request.headers.get("authorization") == "Bearer " + TOKEN
        path = request.url.path.removeprefix("/api/judge/v1/contest")
        assert path != request.url.path
        if path == "/artifacts/lookup":
            self.cache_lookups.append(request.headers.get("X-ZOJ-Judge-Job-Id"))
            hashes = json.loads(request.read())["hashes"]
            return httpx.Response(200, json={"data": {"present": sorted(set(hashes) & self.artifacts.keys())}})
        if path.startswith("/artifacts/"):
            checksum = path.split("/")[-1]
            if request.method == "HEAD":
                return httpx.Response(204 if checksum in self.artifacts else 404)
            assert request.method == "PUT"
            data = request.read()
            if self.max_artifact_bytes is not None and len(data) > self.max_artifact_bytes:
                return httpx.Response(413)
            self.artifacts[checksum] = data
            assert hashlib.sha256(data).hexdigest() == checksum
            return httpx.Response(200, json={"data": {"sha256": checksum}})
        if request.method == "POST" and path == "/jobs":
            body = json.loads(request.read())
            self.assignments[body["id"]] = body
            self.source_jobs[body["id"]] = request.headers.get("X-ZOJ-Source-Job-Id")
            self.jobs[body["id"]] = {"status": "waiting"}
            return httpx.Response(202, json={"data": self.jobs[body["id"]]})
        if path.endswith("/result"):
            result = self.detached_results.get(path.split("/")[-2])
            return httpx.Response(200, json={"result": result}) if result else httpx.Response(404)
        job_id = path.split("/")[-1]
        if request.method == "DELETE" and job_id in self.jobs:
            self.jobs[job_id] = {"status": "cancelled"}
        if job_id not in self.jobs:
            return httpx.Response(404)
        return httpx.Response(200, json={"data": self.jobs[job_id]})


@pytest.fixture
def bridge(monkeypatch):
    # These fixtures exercise the legacy optional bundle transport. Shared
    # disk bundles have their own cross-service integration coverage.
    from app.services import prepared_judging
    monkeypatch.setattr(prepared_judging,'warm',lambda *args,**kwargs:None)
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
    assert fake.cache_lookups == [job_id]
    assert relay.cache_job.get() is None
    with context.sessions() as db:
        assert submitted["assignment"]["problem"]["contest_title"] == db.get(ContestRow, context.cid).title
    assert fake.source_jobs[job_id] == entry.job_id
    assert "judge_job_id" not in submitted["assignment"]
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
    assert fake.source_jobs[entry.dispatch_id] == entry.job_id
    fake.jobs[entry.dispatch_id] = {"status": "completed", "result": {"final_status": "accepted", "testcase_results": [
        partial, {"index": 2, "final_status": "accepted"},
    ]}}
    relay.reconcile(node, SECRET, entry, client)
    assert store.get_submission(sid).score == 30
    assert rejudging.detail(store, context.cid, batch["rejudging_id"])["status"] == "ready"
    rejudging.decide(store, context.cid, batch["rejudging_id"], "apply", ACTOR)
    assert store.get_submission(sid).score == 100


def test_relay_keeps_distinct_requester_receipts_when_retrying_a_submission(context, bridge):
    fake, client = bridge
    solver = "70300000-0000-4000-8000-000000000001"
    operator = "70300000-0000-4000-8000-000000000002"
    submission = store.create_submission(
        context.cid, context.pid, "team1@example.com", "cpp17", "int main(){}", actor_account_id=solver,
    )
    node = relay.register(SECRET)
    relay.persist_claims(node, SECRET, 4)
    [original] = relay.pending()
    relay.reconcile(node, SECRET, original, client)
    original_ref = fake.source_jobs[original.dispatch_id]
    fake.jobs[original.dispatch_id] = {"status": "failed", "result": {"final_status": "system_error"}}
    relay.reconcile(node, SECRET, original, client)
    assert relay.pending() == []
    assert store.get_submission(submission.submission_id).status == "system_error"
    with context.sessions.begin() as db:
        db.get(TeamMemberRow, "member1").email = "different@example.com"

    store.retry_system_error_submission(context.cid, submission.submission_id, actor_account_id=operator)
    relay.persist_claims(node, SECRET, 4)
    [retry] = relay.pending()
    relay.reconcile(node, SECRET, retry, client)
    retry_ref = fake.source_jobs[retry.dispatch_id]
    assert original.job_id == retry.job_id
    assert len({original_ref, retry_ref, original.job_id}) == 3
    for assignment in fake.assignments.values():
        assert "actor_receipt_id" not in assignment["assignment"]
        assert "account_id" not in assignment["assignment"]
    with context.sessions() as db:
        assert resolve_judge_actors(db, [original_ref, retry_ref, original.job_id], []) == {
            "actor_reference_version": 1,
            "source_jobs": {
                original_ref: {"kind": "person", "account_id": solver},
                retry_ref: {"kind": "person", "account_id": operator},
            },
            "core_jobs": {},
        }


@pytest.mark.parametrize("scenario,scoring_mode", [
    ("same_attempt", "icpc"), ("conflicting_metrics", "icpc"), ("restarted_terminal", "icpc"),
    ("restarted_progress", "icpc"), ("restarted_progress", "ioi"),
])
def test_core_verification_evidence_follows_the_active_attempt(context, bridge, caplog, scenario, scoring_mode):
    fake, client = bridge
    store.update_contest_settings(context.cid, scoring_mode=scoring_mode)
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
    capability = "zoj-judge-full-v1" if scoring_mode == "icpc" else "zoj-judge-subtasks-v1"
    assert fake.assignments[job_id]["required_capabilities"] == [CATALOG_CAPABILITY, capability]
    assert fake.assignments[job_id]["queue"] == "bulk"
    assert "warm_on_missing_bundle" not in fake.assignments[job_id]["assignment"]
    assert all(item["input_url"].startswith("artifact://") for item in fake.assignments[job_id]["assignment"]["testcases"])
    [(warm_id, contest_id, problem_id, _, bundle_key)] = store.claim_bundle_warm_jobs()
    assert (contest_id, problem_id) == (context.cid, context.pid)
    assert store.warm_problem_judge_bundle(contest_id, problem_id, expected_key=bundle_key)
    store.complete_bundle_warm_job(warm_id)
    assert not store.claim_bundle_warm_jobs()

    progress_case = {"index": 1, "final_status": "accepted", "runtime_ms": 5, "memory_kb": 150, "output_total_bytes": 2}
    progress = {"status": "judging", "attempts": 1, "testcase_results": [progress_case], "progress_current": 1, "progress_total": 2}
    fake.jobs[job_id] = progress
    relay.reconcile(node, SECRET, entry, client)
    with context.sessions() as db:
        saved = db.get(VerificationExecutionRow, submission.submission_id)
        assert saved.summary["completed"] == 1 and not saved.results[0]["output_available"]
        assert saved.summary["core_attempt"] == 1

    output = b"1\n"
    full_case = {**progress_case, "output_base64": base64.b64encode(output).decode()}
    restarted = scenario.startswith("restarted")
    if restarted or scenario == "conflicting_metrics":
        full_case["runtime_ms"] += 1
    if scenario == "restarted_progress":
        replacement = progress_case | {"runtime_ms": full_case["runtime_ms"]}
        fake.jobs[job_id] = progress | {"attempts": 2, "testcase_results": [replacement]}
        relay.reconcile(node, SECRET, entry, client)
        fake.jobs[job_id] = progress
        relay.reconcile_batch(node, SECRET, [entry], client)
        with context.sessions() as db:
            saved = db.get(VerificationExecutionRow, submission.submission_id)
            assert saved.summary["core_attempt"] == 2 and saved.results[0]["runtime_ms"] == replacement["runtime_ms"]
    fake.jobs[job_id] = {"status": "completed", "attempts": 2 if restarted else 1, "result": {
        "final_status": "accepted", "testcase_results": [full_case, {**full_case, "index": 2}],
    }}
    relay.reconcile(node, SECRET, entry, client)
    assert relay.pending() == []
    reported = store.get_submission(submission.submission_id)
    if scenario == "conflicting_metrics":
        assert reported.status == "system_error" and reported.progress_current == 1
        assert "testcase_results_invalid: testcase_changed" in caplog.text
        assert full_case["output_base64"] not in caplog.text
        return
    assert reported.status == "accepted" and reported.progress_current == 2 and reported.judge_message is None
    with context.sessions() as db:
        saved = db.get(VerificationExecutionRow, submission.submission_id)
        assert saved.full_suite_complete and all(record["output_available"] for record in saved.results)
        assert saved.summary["core_attempt"] == (2 if restarted else 1)
        assert [object_storage.read_bytes(key) for key in saved.storage_keys] == [output, output]


def test_ordinary_ioi_operator_test_does_not_request_bundle_warming(context, bridge):
    fake, client = bridge
    store.create_operator_test_submission(context.cid, context.pid, "cpp17", "int main(){}")
    node = relay.register(SECRET)
    relay.persist_claims(node, SECRET, 4)
    [entry] = relay.pending()
    relay.reconcile(node, SECRET, entry, client)
    assert fake.assignments[entry.dispatch_id]["assignment"]["collect_all_results"] is True
    assert fake.assignments[entry.dispatch_id]["queue"] == "bulk"
    assert not store.claim_bundle_warm_jobs()


@pytest.mark.parametrize("core_status,verdict", [("completed", "accepted"), ("failed", "system_error")])
def test_relay_keeps_pending_dispatch_when_core_result_fetch_is_temporarily_missing(context, bridge, core_status, verdict):
    fake, client = bridge
    sid, _ = create(context, claim=False)
    node = relay.register(SECRET)
    relay.persist_claims(node, SECRET, 4)
    [entry] = relay.pending()
    relay.reconcile(node, SECRET, entry, client)
    fake.jobs[entry.dispatch_id] = {"status": core_status, "result_available": True}
    relay.reconcile_batch(node, SECRET, [entry], client)
    assert relay.pending() == [entry]
    assert store.get_submission(sid).status == "preparing"

    fake.detached_results[entry.dispatch_id] = {
        "final_status": verdict, "judge_message": "원본 진단",
        **({"testcase_results": [{"index": i, "final_status": "accepted"} for i in (1, 2)]} if verdict == "accepted" else {}),
    }
    relay.reconcile_batch(node, SECRET, [entry], client)
    assert relay.pending() == []
    result = store.get_submission(sid)
    assert result.status == verdict and result.judge_message == "원본 진단"


def test_relay_pool_timeout_does_not_drop_the_result_or_skip_other_jobs(context, bridge, monkeypatch):
    fake, client = bridge
    first, _ = create(context, team=1, claim=False)
    second, _ = create(context, team=2, claim=False)
    node = relay.register(SECRET)
    relay.persist_claims(node, SECRET, 4)
    entries = relay.pending()
    for entry in entries:
        relay.reconcile(node, SECRET, entry, client)
        fake.jobs[entry.dispatch_id] = {"status": "completed", "result": {
            "final_status": "accepted", "testcase_results": [{"index": i, "final_status": "accepted"} for i in (1, 2)],
        }}
    report = store.report_judge_result

    def temporarily_busy(job_id, *args, **kwargs):
        if job_id == entries[0].job_id:
            raise DatabasePoolTimeout("test connection pool busy")
        return report(job_id, *args, **kwargs)

    with monkeypatch.context() as pressure:
        pressure.setattr(store, "report_judge_result", temporarily_busy)
        relay.reconcile_batch(node, SECRET, entries, client)
    assert relay.pending() == entries[:1]
    assert {store.get_submission(first).status, store.get_submission(second).status} == {"accepted", "preparing"}
    relay.reconcile_batch(node, SECRET, relay.pending(), client)
    assert relay.pending() == []
    assert store.get_submission(first).status == store.get_submission(second).status == "accepted"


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
    # A bundle is optional: the agent can decline oversized decompressed JSON
    # and still execute the original independently hashed testcase objects.
    assert all(case['input_url'].startswith('artifact://') and case['output_url'].startswith('artifact://')
               for case in bundled['testcases'])
    assert not store.claim_bundle_warm_jobs()


def test_large_testcase_sets_relay_individual_files_without_repeated_warming(context, bridge, monkeypatch):
    fake, client = bridge
    monkeypatch.setattr(store_service, "MAX_INLINE_JUDGE_BUNDLE_BYTES", 3)
    assert store.warm_problem_judge_bundle(context.cid, context.pid) is None
    status = store.problem_judge_bundle_status(context.cid, context.pid)
    assert status["status"] == "individual_files"
    assert status["ready"] is False

    create(context, claim=False)
    node = relay.register(SECRET)
    relay.persist_claims(node, SECRET, 4)
    [entry] = relay.pending()
    relay.reconcile(node, SECRET, entry, client)
    assignment = fake.assignments[entry.dispatch_id]["assignment"]
    assert "bundle_url" not in assignment
    assert all(case["input_url"].startswith("artifact://") for case in assignment["testcases"])
    assert not store.claim_bundle_warm_jobs()


def test_core_rejection_of_a_whole_bundle_falls_back_to_individual_files(context, bridge):
    fake, client = bridge
    assert store.warm_problem_judge_bundle(context.cid, context.pid)
    fake.max_artifact_bytes = 16
    create(context, claim=False)
    node = relay.register(SECRET)
    relay.persist_claims(node, SECRET, 4)
    [entry] = relay.pending()
    relay.reconcile(node, SECRET, entry, client)
    assignment = fake.assignments[entry.dispatch_id]["assignment"]
    assert "bundle_url" not in assignment
    assert set(fake.artifacts.values()) == {b"1\n", b"2\n"}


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


def test_contest_hash_lookup_avoids_per_file_head_and_repeats(bridge, monkeypatch):
    fake, client = bridge
    calls = []
    request = client.request
    def count(method, path, *args, **kwargs):
        calls.append((method, path))
        return request(method, path, *args, **kwargs)
    monkeypatch.setattr(client, 'request', count)
    hashes = [hashlib.sha256(str(i).encode()).hexdigest() for i in range(120)]
    fake.artifacts.update({h: b'' for h in hashes})
    cases = [{"input_sha256": a, "output_sha256": b, "input_storage_key": a, "output_storage_key": b}
             for a,b in zip(hashes[::2],hashes[1::2])]
    for _ in range(2):
        job = relay.materialize({"testcases":cases}, client)
        assert job["testcases"][-1]["output_url"] == "artifact://" + hashes[-1]
    assert calls == [("POST", "/artifacts/lookup")]
