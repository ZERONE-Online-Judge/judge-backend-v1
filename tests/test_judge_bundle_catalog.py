"""Optional warm bundles preserve current typed execution contracts."""
import gzip
import hashlib
import json

import pytest
from sqlalchemy import select

from app.judge_catalog import ACTIVE_LANGUAGES, CATALOG_DIGEST, CATALOG_ID, runtime_profile_id
from app.orm_models import ContestRow, ProblemAssetRow, ProblemRow, TestcaseRow as CaseRow
from app.services.judging_inputs import MAX_INLINE_JUDGE_BUNDLE_BYTES, individual_judge_files_marker
from app.services.storage import object_storage
from app.services.store import store
from tests.test_ioi_subtasks import context, ioi_database


def checker(context, language):
    key = f"synthetic/package-files/checker/{language}"
    content = b"synthetic checker source"
    object_storage.write_bytes(key, content)
    with context.sessions() as db:
        row = ProblemAssetRow(contest_id=context.cid, problem_id=context.pid,
            original_filename="checker.versioned", storage_key=key,
            mime_type="text/plain", file_size=len(content), sha256=hashlib.sha256(content).hexdigest(),
            source_language=language)
        db.add(row);db.commit()
        return row.asset_id


@pytest.mark.parametrize("language", ACTIVE_LANGUAGES)
def test_warm_bundle_retains_exact_checker_language_profile(context, language):
    checker(context, language)
    key = store.warm_problem_judge_bundle(context.cid, context.pid)
    assert key is not None
    value = json.loads(gzip.decompress(object_storage.read_bytes(key)))
    assert value["catalog_id"] == CATALOG_ID
    assert value["catalog_digest"] == CATALOG_DIGEST
    [asset] = value["package_files"]
    assert asset["source_language"] == language
    assert asset["runtime_profile_id"] == runtime_profile_id(language)


def test_same_checker_bytes_with_different_profile_invalidate_bundle(context):
    identifier = checker(context, "cpp14")
    first = store.warm_problem_judge_bundle(context.cid, context.pid)
    with context.sessions() as db:
        db.get(ProblemAssetRow, identifier).source_language = "cpp23"
        db.commit()
    second = store.warm_problem_judge_bundle(context.cid, context.pid)
    assert second != first
    assert json.loads(gzip.decompress(object_storage.read_bytes(first)))["package_files"][0]["source_language"] == "cpp14"
    assert json.loads(gzip.decompress(object_storage.read_bytes(second)))["package_files"][0]["source_language"] == "cpp23"


def test_json_escaping_over_bundle_budget_falls_back_to_individual_objects(context):
    # The original data sum is below 8 MiB; JSON escaping expands NUL sixfold.
    content = b"\0" * (MAX_INLINE_JUDGE_BUNDLE_BYTES // 5)
    object_storage.write_bytes("synthetic-json-expansion", content)
    with context.sessions() as db:
        case = db.scalar(select(CaseRow).where(CaseRow.testcase_set_id == context.setid, CaseRow.display_order == 1))
        case.input_storage_key = "synthetic-json-expansion"
        case.input_sha256 = hashlib.sha256(content).hexdigest()
        db.commit()
        problem = db.get(ProblemRow, context.pid)
        cases = list(db.scalars(select(CaseRow).where(CaseRow.testcase_set_id == context.setid)))
        key = store._judge_bundle_key(context.cid, problem, context.setid, cases, [])
    assert store.warm_problem_judge_bundle(context.cid, context.pid) is None
    assert object_storage.size_bytes(key) is None
    assert object_storage.read_bytes(individual_judge_files_marker(key)) == b"1"
    assert object_storage.read_bytes("synthetic-json-expansion") == content


def test_inferred_checker_language_and_current_catalog_change_cache_key(context, monkeypatch):
    from app.services import store as store_module
    identifier = checker(context, "cpp17")
    with context.sessions() as db:
        asset = db.get(ProblemAssetRow, identifier)
        asset.original_filename, asset.source_language = "checker.cpp", None
        db.commit()
    first = store.warm_problem_judge_bundle(context.cid, context.pid)
    with context.sessions() as db:
        db.get(ProblemAssetRow, identifier).original_filename = "checker.py"
        db.commit()
    second = store.warm_problem_judge_bundle(context.cid, context.pid)
    assert second != first
    assert json.loads(gzip.decompress(object_storage.read_bytes(second)))["package_files"][0]["source_language"] == "python311"
    monkeypatch.setattr(store_module, "CATALOG_DIGEST", "0" * 64)
    assert store.warm_problem_judge_bundle(context.cid, context.pid) not in {first, second}


def test_legacy_editor_bundle_retains_catalog_identity():
    from types import SimpleNamespace
    from app.services.editor_judging import optional_testcase_bundle
    case = SimpleNamespace(index=1, input_sha="input", answer_sha="output")
    raw = optional_testcase_bundle([case], {"input": b"19 23\n", "output": b"42\n"})
    value = json.loads(gzip.decompress(raw))
    assert (value["catalog_id"], value["catalog_digest"]) == (CATALOG_ID, CATALOG_DIGEST)
    assert value["testcases"][0]["input_text"] == "19 23\n"


def test_large_bundle_warm_uses_shared_artifacts_and_status_without_inline_json(context,monkeypatch):
    from app.settings import settings
    from app.services import prepared_judging
    monkeypatch.setattr(settings,'core_judge_api_url','http://judge.test/api')
    monkeypatch.setattr(settings,'core_judge_token',__import__('pydantic').SecretStr('x'*32))
    monkeypatch.setattr(settings,'core_judge_worker_secret',__import__('pydantic').SecretStr('y'*32))
    from app.workers import core_judge
    uploaded=[];requests=[]
    class Client:
        def __init__(self,http):pass
        def prime(self,assignment):return set()
        def upload(self,key,expected_hash=None,**kwargs):
            uploaded.append(key);return 'artifact://'+expected_hash
        def request(self,method,path,payload=None):
            requests.append(payload)
            return {'enabled':True,'key':'a'*64,'state':'pending','checker_state':'pending','format':'zoj-judge-disk-bundle-v1'}
    monkeypatch.setattr(core_judge,'JudgeClient',Client)
    content=b'x'*(20*1024**2);key='synthetic-large-input'
    object_storage.write_bytes(key,content)
    with context.sessions()as db:
        case=db.scalar(select(CaseRow).where(CaseRow.testcase_set_id==context.setid,CaseRow.display_order==1))
        case.input_storage_key=key;case.input_sha256=hashlib.sha256(content).hexdigest();db.commit()
    saved=store.warm_problem_judge_bundle(context.cid,context.pid)
    assert saved==prepared_judging.receipt_key(context.cid,context.pid)
    assert key in uploaded
    assert all('input_text'not in t for t in requests[0]['assignment']['testcases'])
    assert len(json.dumps(requests[0]))<8192
    assert json.loads(object_storage.read_bytes(saved))['key']=='a'*64


def test_schedule_coalesces_only_eligible_contests(context):
    from datetime import timedelta
    from app.models import ContestStatus, now_utc
    from app.orm_models import ContestRow
    from app.services.prepared_judging import schedule
    with context.sessions() as db:
        row = db.get(ContestRow, context.cid)
        row.start_at = now_utc() - timedelta(days=3)
        row.end_at = now_utc() - timedelta(days=2)
        db.commit()
    schedule(store)
    assert not store.claim_bundle_warm_jobs()
    now = now_utc()
    with context.sessions() as db:
        row = db.get(ContestRow, context.cid)
        row.status = ContestStatus.SCHEDULED.value
        row.start_at = now + timedelta(hours=1)
        row.end_at = now + timedelta(hours=2)
        db.commit()
    schedule(store)
    assert not store.claim_bundle_warm_jobs()
    with context.sessions() as db:
        row = db.get(ContestRow, context.cid)
        row.start_at = now + timedelta(minutes=15)
        db.commit()
    schedule(store)
    schedule(store)
    assert not store.claim_bundle_warm_jobs(settle_seconds=30)
    [job] = store.claim_bundle_warm_jobs()
    schedule(store)
    assert not store.claim_bundle_warm_jobs()
    # An edit during the upload reserves one follow-up, not one per edit.
    for _ in range(3):
        store.enqueue_bundle_warm(context.cid, context.pid)
    store.complete_bundle_warm_job(job[0])
    [second] = store.claim_bundle_warm_jobs()
    store.complete_bundle_warm_job(second[0])
    schedule(store)
    assert not store.claim_bundle_warm_jobs()


def test_modified_problem_does_not_publish_a_stale_receipt(context, monkeypatch):
    from app.services import prepared_judging
    from app.settings import settings
    from app.workers import core_judge
    from pydantic import SecretStr
    monkeypatch.setattr(settings,'core_judge_api_url','http://judge.test/api')
    monkeypatch.setattr(settings,'core_judge_token',SecretStr('x'*32))
    monkeypatch.setattr(settings,'core_judge_worker_secret',SecretStr('y'*32))
    key = prepared_judging.receipt_key(context.cid,context.pid)
    class Client:
        def __init__(self,http):pass
        def prime(self,payload):return set()
        def upload(self,key,expected_hash,**kwargs):return 'artifact://'+expected_hash
        def request(self,method,path,payload):
            assert path.startswith('/prepared?distribute=false&protect_until=')
            with context.sessions() as db:
                db.get(ProblemRow,context.pid).time_limit_ms += 100
                db.commit()
            object_storage.write_bytes(key, b'new')
            return {'enabled':True,'key':'a'*64}
    monkeypatch.setattr(core_judge,'JudgeClient',Client)
    assert prepared_judging.warm(store,context.cid,context.pid) is None
    assert object_storage.read_bytes(key) == b'new'


def test_protection_tracks_extension_and_rebuilds_after_end(context, monkeypatch):
    from datetime import timedelta
    from app.models import ContestStatus, now_utc
    from app.orm_models import ContestRow
    from app.services import prepared_judging as prep
    from app.settings import settings
    from app.workers import core_judge
    from pydantic import SecretStr

    monkeypatch.setattr(settings, 'core_judge_api_url', 'http://judge.test/api')
    monkeypatch.setattr(settings, 'core_judge_token', SecretStr('x'*32))
    monkeypatch.setattr(settings, 'core_judge_worker_secret', SecretStr('y'*32))
    now = now_utc()
    paths = []
    class Client:
        def __init__(self, http): pass
        def request(self, method, path):
            paths.append(path)
            return {"healthy":len(paths) == 1}
    monkeypatch.setattr(core_judge, 'JudgeClient', Client)
    with context.sessions() as db:
        row = db.get(ContestRow, context.cid)
        row.start_at = now - timedelta(hours=2)
        row.end_at = now - timedelta(hours=1)
        row.status = ContestStatus.ENDED.value
        assert prep.protection_end(row) == int((now + timedelta(hours=23)).timestamp())
        db.commit()
    prep.schedule(store)
    [job] = store.claim_bundle_warm_jobs()
    store.complete_bundle_warm_job(job[0])
    object_storage.write_bytes(prep.receipt_key(context.cid,context.pid), json.dumps({'key':'a'*64}).encode())
    prep.schedule(store)
    assert not store.claim_bundle_warm_jobs()
    assert paths[-1].endswith('/protect?until='+str(int((now+timedelta(hours=23)).timestamp())))
    with context.sessions() as db:
        row = db.get(ContestRow, context.cid)
        row.end_at = now + timedelta(hours=4)
        row.status = ContestStatus.RUNNING.value
        db.commit()
    prep.schedule(store)
    assert paths[-1].endswith('/protect?until='+str(int((now+timedelta(hours=28)).timestamp())))
    assert len(store.claim_bundle_warm_jobs()) == 1
    with context.sessions() as db:
        row = db.get(ContestRow, context.cid)
        row.end_at = now - timedelta(hours=25)
        db.commit()
    prep.schedule(store)
    assert len(paths) == 2


def test_protected_edit_repairs_previous_without_replacing_latest(context, monkeypatch):
    from app.services import prepared_judging as prep
    from app.settings import settings
    from app.workers import core_judge
    from pydantic import SecretStr
    monkeypatch.setattr(settings, 'core_judge_api_url', 'http://judge.test/api')
    monkeypatch.setattr(settings, 'core_judge_token', SecretStr('x'*32))
    monkeypatch.setattr(settings, 'core_judge_worker_secret', SecretStr('y'*32))
    monkeypatch.setattr(prep, 'protection_end', lambda contest: 2100000000)
    posts, protected = [], []
    class Client:
        def __init__(self, http): pass
        def prime(self, payload): return set()
        def upload(self, key, expected_hash, **kwargs): return 'artifact://'+expected_hash
        def request(self, method, path, payload=None):
            if method == 'GET':
                return {'state': 'ready'}
            if payload:
                with context.sessions() as db:
                    problem = payload['assignment']['problem']
                    assert problem['contest_title'] == db.get(ContestRow, context.cid).title
                    assert problem['title'] == db.get(ProblemRow, context.pid).title
                    assert problem['problem_code'] == db.get(ProblemRow, context.pid).problem_code
                files = payload['assignment']['package_files']
                posts.append((path, files))
                return {'enabled': True, 'key': ('b' if files else 'a') * 64}
            protected.append(path)
            return {'healthy': len(protected) == 1 or 'b'*64 in path}
    monkeypatch.setattr(core_judge, 'JudgeClient', Client)
    cid, pid = context.cid, context.pid
    assert prep.warm(store, cid, pid)['key'] == 'a'*64
    checker(context, 'cpp17')
    client = Client(None)
    assert not prep.check_copy(store, client, cid, pid, 2100000000)
    assert prep.warm(store, cid, pid)['key'] == 'b'*64
    assert prep.warm(store, cid, pid)['key'] == 'b'*64
    receipt = prep.read_receipt(cid, pid)
    assert len(receipt['protected_versions']) == 2
    assert prep.check_copy(store, client, cid, pid, 2100000020)
    assert all(url.endswith('until=2100000020') for url in protected[-2:])
    assert posts[-1] == ('/prepared?distribute=false&protect_until=2100000020', [])
    assert prep.read_receipt(cid, pid) == receipt
    assert 'protected_versions' not in prep.status(cid, pid)
