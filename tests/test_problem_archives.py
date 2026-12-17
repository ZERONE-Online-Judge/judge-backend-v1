import hashlib
import gzip
import io
import json
import os
import stat
import zipfile
from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

os.environ.setdefault('ENABLE_DEMO_SEED', 'true')
os.environ.setdefault('ALLOW_EMPTY_OTP', 'true')
from app.main import app
from app.database import SessionLocal
from app.models import ContestStatus, now_utc
from app.orm_models import BundleWarmQueueItemRow, ProblemAssetRow, ProblemRow, TestcaseRow as CaseRow, TestcaseSetRow as CaseSetRow
from app.services.store import store
from app.services.storage import object_storage
from app.services import problem_archive as archive_service

client = TestClient(app)


def login(email):
    client.cookies.clear()
    response = TestClient(app).post('/api/auth/general/otp/verify', json={'email': email, 'otp_code': '', 'force_new_session': True})
    assert response.status_code == 200, response.text
    return {'Authorization': 'Bearer ' + response.json()['data']['operator_session']['access_token']}


@pytest.fixture
def context():
    marker = uuid4().hex
    contest = store.create_contest('문제 백업 '+marker, 'ZOJ', '', now_utc()+timedelta(days=3), status=ContestStatus.OPEN)
    cid = contest.contest_id
    owner = store.upsert_contest_operator(cid, f'archive-{marker}@example.com', '출제자', ['master'])
    reviewer = store.upsert_contest_operator(cid, f'review-{marker}@example.com', '검수자', ['problem_reviewer'])
    division = store.create_contest_division(cid, 'A', '초등부', '', 1)
    target = store.create_contest_division(cid, 'B', '중등부', '', 2)
    problem = store.create_problem(cid, division.division_id, 'A', '한글 파일 복원', '', 1500, 256, {'java8': {'time_limit_ms': 3000}}, 1)
    pid = problem.problem_id
    contents = {'image': b'\x89PNG\r\n\x1a\nfixture', 'checker': b'int main(){return 0;}\n', 'resource': b'// testlib fixture\n',
                'solution': b'print(sum(map(int,input().split())))\n', 'old-input': b'1 2\r\n', 'old-output': b'3\r\n', 'new-input': b'5 6\n\x00', 'new-output': b''}
    keys = {name: f'contests/{cid}/problems/{pid}/'+({'image':'assets/image.png','checker':'package-files/checker/checker.cpp','resource':'support/package-resource/testlib.h','solution':'verification-solutions/wrong_answer/wrong.py'}.get(name, 'testcases/'+name)) for name in contents}
    for name, content in contents.items(): object_storage.write_bytes(keys[name], content)
    with SessionLocal() as db:
        ids = {}
        for name, filename, mime in [('image','그림.png','image/png'),('checker','checker.cpp','text/plain'),('resource','testlib.h','text/plain'),('solution','wrong.py','text/plain')]:
            aid = str(uuid4());ids[name]=aid
            db.add(ProblemAssetRow(asset_id=aid, contest_id=cid, problem_id=pid, original_filename=filename, storage_key=keys[name], mime_type=mime, file_size=len(contents[name]), sha256=hashlib.sha256(contents[name]).hexdigest(), asset_status='active'))
        row = db.get(ProblemRow,pid)
        row.statement = '<!--ZOJ_META:'+json.dumps({'inputDescription':'두 수', 'outputDescription':'합', 'note':'보충', 'examples':[{'input':'1 2\n','output':'3\n','note':'예제'}]},ensure_ascii=False)+'-->\n본문 ![그림](asset://'+ids['image']+')\n![이전 링크](/api/storage/objects/'+keys['image']+'?expires=1&signature=old)'
        row.editorial='해설 ![풀이 그림](asset://'+ids['image']+')'
        for version in [1,2]:
            sid=str(uuid4());db.add(CaseSetRow(testcase_set_id=sid,problem_id=pid,version=version,is_active=version==2));db.flush()
            prefix='old' if version==1 else 'new'
            db.add(CaseRow(testcase_set_id=sid,display_order=1,input_storage_key=keys[prefix+'-input'],output_storage_key=keys[prefix+'-output'],input_sha256=hashlib.sha256(contents[prefix+'-input']).hexdigest(),output_sha256=hashlib.sha256(contents[prefix+'-output']).hexdigest(),time_limit_ms_override=2000,memory_limit_mb_override=128))
        db.commit()
    return {'cid':cid,'pid':pid,'division':target.division_id,'owner':login(str(owner.email)),'reviewer':login(str(reviewer.email)), 'keys':keys,'contents':contents,'prefix':f'/api/operator/contests/{cid}'}


def export(c):
    response=client.get(c['prefix']+'/problems/'+c['pid']+'/archive',headers=c['owner'])
    assert response.status_code==200,response.text
    assert response.headers['content-type']=='application/zip'
    return response.content


def upload(c,content,action='inspect',code='B',division=None,headers=None):
    params={'division_id':division or c['division'],'problem_code':code} if action=='import' else {}
    return client.post(c['prefix']+'/problem-archives:'+action,params=params,content=content,headers={**(headers or c['owner']),'Content-Type':'application/zip'})


def mutate_zip(content, change):
    with zipfile.ZipFile(io.BytesIO(content)) as source: files={name:source.read(name) for name in source.namelist()}
    manifest=json.loads(files['manifest.json']);change(manifest,files);files['manifest.json']=json.dumps(manifest,ensure_ascii=False).encode()
    result=io.BytesIO()
    with zipfile.ZipFile(result,'w',zipfile.ZIP_DEFLATED) as out:
        for name,data in files.items():out.writestr(name,data)
    return result.getvalue()


@pytest.mark.parametrize('time_ms,memory_mb', [(100, 16), (1234, 16), (250, 4), (15000, 4), (15000, 1024)])
def test_editor_and_legacy_base_limits_survive_archive_roundtrip(context, time_ms, memory_mb):
    c = context
    response = client.patch(c['prefix']+'/problems/'+c['pid'], headers=c['owner'],
                            json={'time_limit_ms': time_ms, 'memory_limit_mb': memory_mb})
    assert response.status_code == 200, response.text
    content = export(c)
    inspected = upload(c, content)
    assert inspected.status_code == 200, inspected.text
    imported = upload(c, content, 'import')
    assert imported.status_code == 200, imported.text
    copied = imported.json()['data']
    assert copied['time_limit_ms'] == time_ms
    assert copied['memory_limit_mb'] == memory_mb


def multilingual_values(c):
    image = next(a for a in store.problem_assets_for_problem(c['cid'], c['pid']) if a.mime_type == 'image/png')
    return {'default_statement_language': 'korean',
            'statement_translations': {'English': {'title': 'Sum $a+b$', 'statement': '<!--ZOJ_META:'+json.dumps({'inputDescription': 'Two integers', 'outputDescription': 'Their sum', 'note': 'English note', 'examples': [{'input': '1 2\n', 'output': '3\n', 'note': 'English sample'}]})+'-->\nEnglish $a+b$ ![image](asset://'+image.asset_id+')'}},
            'editorial_translations': {'english': 'PRIVATE English ![image](/api/storage/objects/'+c['keys']['image']+'?expires=1&signature=old)'}}


def test_multilingual_archive_and_copy_preserve_documents_and_rewrite_all_assets(context):
    c = context
    values = multilingual_values(c)
    response = client.patch(c['prefix']+'/problems/'+c['pid'], headers=c['owner'], json=values)
    assert response.status_code == 200, response.text
    assert response.json()['data']['default_statement_language'] == 'ko'
    source = store.problems[c['pid']]
    assert set(source.statement_translations) == {'en'}
    content = export(c)
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        metadata = json.loads(z.read('manifest.json'))['problem']
    assert 'asset://asset-' in metadata['statement_translations']['en']['statement']
    assert 'asset://asset-' in metadata['editorial_translations']['en']
    assert 'signature=' not in metadata['editorial_translations']['en']
    preview = upload(c, content).json()['data']
    assert preview['statement_languages'] == ['ko', 'en']
    imported = upload(c, content, 'import')
    assert imported.status_code == 200, imported.text
    copied = client.post(c['prefix']+'/problems:copy', headers=c['owner'], json={'source_problem_id': c['pid'], 'target_division_id': c['division'], 'problem_code': 'C', 'display_order': 2})
    assert copied.status_code == 200, copied.text
    for target in [imported.json()['data'], copied.json()['data']]:
        image = next(a for a in store.problem_assets_for_problem(c['cid'], target['problem_id']) if a.mime_type == 'image/png')
        assert target['default_statement_language'] == 'ko'
        assert target['statement_translations']['en']['title'] == 'Sum $a+b$'
        assert f'asset://{image.asset_id}' in target['statement_translations']['en']['statement']
        assert f'asset://{image.asset_id}' in target['editorial_translations']['en']
        assert f'asset://{image.asset_id}' in target['statement']
        again = upload(c, export({**c, 'pid': target['problem_id']}))
        assert again.status_code == 200, again.text


def test_create_problem_accepts_a_non_korean_default_and_keeps_legacy_defaults(context):
    c = context
    result = client.post(c['prefix']+'/problems', headers=c['owner'], json={
        'division_id': c['division'], 'problem_code': 'D', 'title': 'English default',
        'statement': 'English body', 'time_limit_ms': 1000, 'memory_limit_mb': 128,
        'display_order': 1, 'default_statement_language': 'English',
        'statement_translations': {'KO': {'title': '한국어', 'statement': '한국어 본문'}},
        'editorial_translations': {'ko': '비공개 한국어 해설'},
    })
    assert result.status_code == 200, result.text
    saved = store.problems[result.json()['data']['problem_id']]
    assert saved.default_statement_language == 'en'
    assert saved.statement_translations['ko'].title == '한국어'
    assert saved.editorial_translations['ko'] == '비공개 한국어 해설'
    assert store.problems[c['pid']].default_statement_language == 'ko'
    assert store.problems[c['pid']].statement_translations == {}


@pytest.mark.parametrize('values', [
    {'statement_translations': {'ko': {'statement': 'duplicate default'}}},
    {'editorial_translations': {'korean': 'duplicate default'}},
    {'statement_translations': {'en': {'statement': 'one'}, 'English': {'statement': 'two'}}},
    {'statement_translations': {'../en': {'statement': 'invalid code'}}},
    {'statement_translations': {'en': {'statement': 'body', 'editorial': 'private text in public field'}}},
    {'editorial_translations': {'en': '가' * (4 * 1024 * 1024 // 3 + 1)}},
])
def test_invalid_translations_do_not_change_problem(context, values):
    c = context
    before = store.problems[c['pid']].model_dump()
    response = client.patch(c['prefix']+'/problems/'+c['pid'], headers=c['owner'], json=values)
    assert response.status_code == 422, response.text[:300]
    assert store.problems[c['pid']].model_dump() == before


def test_archive_rejects_missing_translated_asset_and_default_collision(context):
    c = context
    for statement in ['English ![](asset://missing)', 'English']:
        def change(manifest, _):
            manifest['problem']['statement_translations'] = {'en': {'title': 'English', 'statement': statement}}
            if statement == 'English':
                manifest['problem']['default_statement_language'] = 'English'
        result = upload(c, mutate_zip(export(c), change))
        assert result.status_code == 422, result.text


def test_participant_payload_keeps_all_editorials_private_until_allowed(context):
    from app.routers.participant import _problem_payload
    c = context
    store.update_problem(c['cid'], c['pid'], **multilingual_values(c))
    problem = store.problems[c['pid']]
    private = _problem_payload(problem, {})
    assert private['editorial'] == '' and private['editorial_translations'] == {}
    assert private['statement_translations']['en']['title'] == 'Sum $a+b$'
    public = _problem_payload(problem, {}, include_editorial=True)
    assert 'PRIVATE English' in public['editorial_translations']['en']


def test_participant_api_does_not_expose_editor_snapshot_or_solution_assets(context):
    c = context
    store.update_problem(c['cid'], c['pid'], **multilingual_values(c))
    key = f"contests/{c['cid']}/problems/{c['pid']}/assets/old-editor-project.json"
    data = b'{"private_tutorial":"secret", "solutions":"private"}'
    object_storage.write_bytes(key, data)
    store.create_problem_asset(c['cid'], c['pid'], 'editor-project.json', key, 'application/json', len(data), hashlib.sha256(data).hexdigest())
    blob_key = key+'-blob'
    object_storage.write_bytes(blob_key, b'private test output')
    store.create_problem_asset(c['cid'], c['pid'], 'blob-'+('a'*64)+'.bin', blob_key, 'application/octet-stream', 19, 'a'*64)
    store.update_contest_settings(c['cid'], status='ended', start_at=now_utc()-timedelta(days=1), end_at=now_utc()-timedelta(hours=1), problem_access_after_end='public', editorial_access_after_end='private')
    result = client.get(f"/api/contests/{c['cid']}/problems/{c['pid']}")
    assert result.status_code == 200, result.text
    fields = result.json()['data']
    assert fields['editorial'] == '' and fields['editorial_translations'] == {}
    assert fields['statement_translations']['en']['title'] == 'Sum $a+b$'
    result = client.get(f"/api/contests/{c['cid']}/problems/{c['pid']}/assets")
    assert result.status_code == 200, result.text
    files = {a['original_filename'] for a in result.json()['data']}
    assert files == {'그림.png'}


def test_editor_multilingual_zip_imports_into_zoj(context):
    path = os.environ.get('ZOJ_MULTILINGUAL_ARTIFACT')
    if not path:
        pytest.skip('Optional cross-service Editor artifact not provided')
    from pathlib import Path
    c = context
    content = Path(path).read_bytes()
    result = upload(c, content, 'import')
    assert result.status_code == 200, result.text
    problem = result.json()['data']
    assert problem['default_statement_language'] == 'en'
    assert problem['title'] == 'Sum in English'
    assert '$a+b$' in problem['statement']
    assert '한국어 본문' in problem['statement_translations']['ko']['statement']
    assert '한국어 해설' in problem['editorial_translations']['ko']
    image = next(a for a in store.problem_assets_for_problem(c['cid'], problem['problem_id']) if a.mime_type == 'image/png')
    assert f'asset://{image.asset_id}' in problem['statement_translations']['ko']['statement']
    bundle_key = store.warm_problem_judge_bundle(c['cid'], problem['problem_id'])
    bundle = json.loads(gzip.decompress(object_storage.read_bytes(bundle_key)))
    from app.services.package_builder import is_editor_source_asset
    from types import SimpleNamespace
    assert not any(is_editor_source_asset(SimpleNamespace(**a)) for a in bundle['package_files'])
    assert any(a['original_filename'] == 'testlib.h' for a in bundle['package_files'])


def test_round_trip_restores_all_bytes_metadata_versions_and_references(context):
    c=context
    runtime_error_source = b"raise RuntimeError('verification test')\n"
    runtime_error_key = f"contests/{c['cid']}/problems/{c['pid']}/verification-solutions/runtime_error/error.py"
    object_storage.write_bytes(runtime_error_key, runtime_error_source)
    store.create_problem_asset(
        c['cid'], c['pid'], 'error.py', runtime_error_key, 'text/plain',
        len(runtime_error_source), hashlib.sha256(runtime_error_source).hexdigest(),
    )
    content=export(c)
    preview=upload(c,content);assert preview.status_code==200,preview.text
    details=preview.json()['data'];assert details['example_count']==1;assert details['asset_count']==5;assert details['testcase_count']==2
    assert [v['is_active'] for v in details['testcase_sets']]==[False,True]
    imported=upload(c,content,'import');assert imported.status_code==200,imported.text
    problem=imported.json()['data'];assert problem['division_id']==c['division'];assert problem['problem_code']=='B';assert problem['language_resource_limits']['java8']['time_limit_ms']==3000
    assert c['pid'] not in problem['statement'];assert 'expires=' not in problem['statement']
    assets=store.problem_assets_for_problem(c['cid'],problem['problem_id']);image=next(a for a in assets if a.mime_type=='image/png')
    assert f'asset://{image.asset_id}' in problem['statement'] and f'asset://{image.asset_id}' in problem['editorial']
    assert len(assets)==5
    assert any('/verification-solutions/wrong_answer/' in a.storage_key for a in assets)
    error = next(a for a in assets if '/verification-solutions/runtime_error/' in a.storage_key)
    assert object_storage.read_bytes(error.storage_key) == runtime_error_source
    assert any('/package-files/package-resource/' in a.storage_key for a in assets)
    for asset in assets:assert hashlib.sha256(object_storage.read_bytes(asset.storage_key)).hexdigest()==asset.sha256
    versions=store.testcase_sets_for_problem(c['cid'],problem['problem_id'])
    for item,prefix in zip(versions,['old','new']):
        case=item['testcases'][0];assert object_storage.read_bytes(case['input_storage_key'])==c['contents'][prefix+'-input'];assert object_storage.read_bytes(case['output_storage_key'])==c['contents'][prefix+'-output'];assert case['time_limit_ms_override']==2000;assert case['memory_limit_mb_override']==128
    # The imported copy can be exported and imported again, even in another contest.
    second=export({**c,'pid':problem['problem_id']})
    again=upload(c,second,'import',code='C');assert again.status_code==200,again.text


def test_permissions_contest_scope_lock_and_duplicate_codes(context):
    c=context;content=export(c)
    assert client.get(c['prefix']+'/problems/'+c['pid']+'/archive',headers=c['reviewer']).status_code==403
    assert upload(c,content,headers=c['reviewer']).status_code==403
    assert client.get(c['prefix']+'/problems/'+c['pid']+'/archive').status_code==401
    other=store.create_contest('다른 대회', 'ZOJ', '', now_utc()+timedelta(days=3),status=ContestStatus.OPEN)
    assert client.get(f'/api/operator/contests/{other.contest_id}/problems/{c["pid"]}/archive',headers=c['owner']).status_code==403
    assert upload(c,content,'import',division=str(uuid4())).status_code==404
    first=upload(c,content,'import');assert first.status_code==200,first.text
    assert upload(c,content,'import').status_code==409
    store.update_contest_settings(c['cid'],status='running',start_at=now_utc()-timedelta(minutes=1),end_at=now_utc()+timedelta(hours=1))
    assert upload(c,content,'import',code='C').status_code==409


def test_shared_archive_files_keep_distinct_asset_storage_and_references(context):
    c = context
    def aliases(manifest, _):
        for number, original in enumerate(list(manifest['assets'])[:2], 9000):
            alias = {**original, 'id': f'asset-{number}'}
            manifest['assets'].append(alias)
            if original['mime_type'] == 'image/png':
                manifest['problem']['statement'] += f'\n![alias](asset://{alias["id"]})'
    content = mutate_zip(export(c), aliases)
    response = upload(c, content, 'import')
    assert response.status_code == 200, response.text
    problem = response.json()['data']
    assets = store.problem_assets_for_problem(c['cid'], problem['problem_id'])
    assert len(assets) == 6
    assert len({a.storage_key for a in assets}) == len(assets)
    images = [a for a in assets if a.mime_type == 'image/png']
    assert len(images) == 2
    for asset in images:
        assert f'asset://{asset.asset_id}' in problem['statement']
    for asset in assets:
        assert hashlib.sha256(object_storage.read_bytes(asset.storage_key)).hexdigest() == asset.sha256
    # The resulting package remains portable after restoring all aliases.
    again = upload(c, export({**c, 'pid': problem['problem_id']}), 'import', code='C')
    assert again.status_code == 200, again.text


@pytest.mark.parametrize('constraint, expected_code', [
    ('ix_problem_assets_storage_key', 'problem_archive_data_conflict'),
    ('uq_problem_division_code', 'problem_archive_code_conflict'),
])
def test_database_conflicts_report_the_actual_type_and_roll_back(context, monkeypatch, constraint, expected_code):
    from types import SimpleNamespace
    from sqlalchemy import event
    from sqlalchemy.exc import IntegrityError
    c = context
    content = export(c)
    sessions = archive_service.SessionLocal
    written = []
    write = object_storage.write_stream
    def track_write(key, *args):
        written.append(key)
        return write(key, *args)
    def fail_commit(db):
        original = RuntimeError('simulated database constraint conflict')
        original.diag = SimpleNamespace(constraint_name=constraint)
        raise IntegrityError('INSERT', {}, original)
    def session():
        db = sessions()
        event.listen(db, 'before_commit', fail_commit)
        return db
    monkeypatch.setattr(archive_service, 'SessionLocal', session)
    monkeypatch.setattr(object_storage, 'write_stream', track_write)
    result = upload(c, content, 'import')
    assert result.status_code == 409, result.text
    assert result.json()['error']['code'] == expected_code
    assert len([p for p in store.problems.values() if p.contest_id == c['cid']]) == 1
    assert written and all(object_storage.size_bytes(key) is None for key in written)


@pytest.mark.parametrize('kind',['hash','missing','traversal','version','active','reference','unknown','duplicate_json','symlink'])
def test_invalid_archives_do_not_create_any_problem(context,kind):
    c=context;content=export(c)
    def change(m,files):
        if kind=='hash':files[m['files'][0]['path']]=b'wrong'
        if kind=='missing':del files[m['files'][0]['path']]
        if kind=='traversal':files['../evil']=b'bad'
        if kind=='version':m['version']=999
        if kind=='active':m['testcase_sets'][0]['is_active']=True
        if kind=='reference':m['problem']['statement']='![x](asset://asset-999)'
        if kind=='unknown':m['files'][0]['url']='http://127.0.0.1/secret'
    content=mutate_zip(content,change)
    if kind in {'duplicate_json','symlink'}:
        buffer=io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(content)) as source,zipfile.ZipFile(buffer,'w') as output:
            for info in source.infolist():
                data=source.read(info)
                if kind=='duplicate_json' and info.filename=='manifest.json':data=data.replace(b'"version": 1',b'"version": 1, "version": 1',1)
                if kind=='symlink' and info.filename!='manifest.json':info.external_attr=(stat.S_IFLNK|0o777)<<16
                output.writestr(info,data)
        content=buffer.getvalue()
    response=upload(c,content,'import');assert response.status_code==422,response.text
    assert len([p for p in store.problems.values() if p.contest_id==c['cid']])==1


def test_storage_failure_rolls_back_database_and_uploaded_objects(context,monkeypatch):
    c=context;content=export(c);written=[];real_write=object_storage.write_stream
    def fail(key,*args):
        written.append(key)
        real_write(key,*args)
        if len(written)==2:raise OSError('simulated storage outage')
    monkeypatch.setattr(object_storage,'write_stream',fail)
    assert upload(c,content,'import').status_code == 503
    assert len([p for p in store.problems.values() if p.contest_id==c['cid']])==1
    assert written and all(object_storage.size_bytes(key) is None for key in written)
    with SessionLocal() as db:
        assert db.scalar(select(BundleWarmQueueItemRow).where(BundleWarmQueueItemRow.contest_id==c['cid'])) is None


def test_missing_source_file_blocks_export_and_limits_block_upload(context,monkeypatch):
    c=context;object_storage.delete(c['keys']['image'])
    response=client.get(c['prefix']+'/problems/'+c['pid']+'/archive',headers=c['owner'])
    assert response.status_code==409,response.text
    from app.routers import problem_archives
    monkeypatch.setattr(problem_archives,'MAX_UPLOAD',10)
    assert upload(c,b'X'*11).status_code==413


def test_import_can_target_another_contest_without_reusing_source_files(context):
    c=context;content=export(c)
    other=store.create_contest('다른 대회로 복원', 'ZOJ', '', now_utc()+timedelta(days=4),status=ContestStatus.OPEN)
    cid=other.contest_id
    owner=store.upsert_contest_operator(cid,f'new-archive-{uuid4().hex}@example.com','새 출제자',['master'])
    division=store.create_contest_division(cid,'NEW','새 유형')
    target={**c,'prefix':f'/api/operator/contests/{cid}','division':division.division_id,'owner':login(str(owner.email))}
    response=upload(target,content,'import',code='NEW');assert response.status_code==200,response.text
    pid=response.json()['data']['problem_id']
    assert pid!=c['pid']
    assets=store.problem_assets_for_problem(cid,pid)
    assert all(a.storage_key.startswith(f'contests/{cid}/problems/{pid}/') for a in assets)
    assert all(c['cid'] not in a.storage_key for a in assets)
    assert len(store.testcase_sets_for_problem(cid,pid))==2


def test_unpacked_size_limit_and_missing_asset_reference_are_rejected(context,monkeypatch):
    c=context;content=export(c)
    monkeypatch.setattr(archive_service,'MAX_UNPACKED',100)
    assert upload(c,content,'import').status_code==422
    assert len([p for p in store.problems.values() if p.contest_id==c['cid']])==1


def test_matching_editor_archive_size_boundary(context, tmp_path):
    content = export(context)
    assert archive_service.MAX_UPLOAD == 2 * 1024**3
    # A valid ZIP may have a prefix. Keep it sparse to test the size field
    # without loading, hashing or physically writing two GiB.
    with (tmp_path / "boundary.zoj.zip").open("w+b") as source:
        source.seek(archive_service.MAX_UPLOAD - len(content))
        source.write(content)
        assert archive_service.inspect_archive(source)["testcase_count"] == 2
        source.seek(0, os.SEEK_END)
        source.write(b"!")
        with pytest.raises(archive_service.AppError) as error:
            archive_service.inspect_archive(source)
        assert error.value.status_code == 413


@pytest.mark.parametrize('extra', [0, 1])
def test_matching_editor_individual_archive_file_boundary(context, tmp_path, extra):
    content = export(context)
    limit = 128 * 1024**2
    assert archive_service.MAX_FILE == limit
    with zipfile.ZipFile(io.BytesIO(content)) as original:
        manifest = json.loads(original.read('manifest.json'))
        resource = next(asset for asset in manifest['assets'] if asset['category'] == 'package-files/package-resource')
        name = resource['file']
        path = tmp_path / 'file-boundary.zoj.zip'
        digest = hashlib.sha256()
        with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as target:
            # Stream a highly compressible fixture so the exact boundary is
            # exercised without allocating a 128MiB Python object.
            with target.open(name, 'w') as stream:
                chunk = b'\0' * 1024**2
                for _ in range(128):
                    stream.write(chunk)
                    digest.update(chunk)
                if extra:
                    stream.write(b'\0')
                    digest.update(b'\0')
            for entry in original.infolist():
                if entry.filename not in {name, 'manifest.json'}:
                    target.writestr(entry.filename, original.read(entry))
            declared = next(file for file in manifest['files'] if file['path'] == name)
            declared.update(size=limit + extra, sha256=digest.hexdigest())
            target.writestr('manifest.json', json.dumps(manifest, ensure_ascii=False))
    with path.open('rb') as source:
        if not extra:
            assert archive_service.inspect_archive(source)['testcase_count'] == 2
        else:
            with pytest.raises(archive_service.AppError) as error:
                archive_service.inspect_archive(source)
            assert error.value.code == 'problem_archive_invalid'
            assert '128MiB' in error.value.message


def test_failed_import_is_audited_once_without_archived_content(context):
    c=context;response=upload(c,b'not a zip','import');assert response.status_code==422
    logs=client.get(c['prefix']+'/audit-logs',headers=c['owner']).json()['data']
    events=[event for event in logs if event['path'].endswith('problem-archives:import')]
    assert len(events)==1
    assert events[0]['details']['change_kind']=='failed'
    assert 'body' not in events[0]['details']


def test_contest_start_during_file_copy_rolls_back_import(context,monkeypatch):
    c=context;content=export(c);written=[];real_write=object_storage.write_stream
    contest=store.contests[c['cid']]
    def write(key,*args):
        real_write(key,*args);written.append(key)
        monkeypatch.setattr(archive_service,'now_utc',lambda:contest.start_at+timedelta(seconds=1))
    monkeypatch.setattr(object_storage,'write_stream',write)
    response=upload(c,content,'import');assert response.status_code==409,response.text
    assert len([p for p in store.problems.values() if p.contest_id==c['cid']])==1
    assert written and all(object_storage.size_bytes(key) is None for key in written)
    with SessionLocal() as db:
        assert db.scalar(select(BundleWarmQueueItemRow).where(BundleWarmQueueItemRow.contest_id==c['cid'])) is None


def test_import_automatically_queues_bundle_and_worker_builds_restored_files(context):
    c=context
    response=upload(c,export(c),'import');assert response.status_code==200,response.text
    pid=response.json()['data']['problem_id']
    status=store.problem_judge_bundle_status(c['cid'],pid)
    assert status['status']=='pending' and not status['ready']
    with SessionLocal() as db:
        jobs=db.scalars(select(BundleWarmQueueItemRow).where(BundleWarmQueueItemRow.problem_id==pid)).all()
        assert len(jobs)==1 and jobs[0].attempts==0
        job_id=jobs[0].bundle_warm_queue_id
    key=store.warm_problem_judge_bundle(c['cid'],pid)
    store.complete_bundle_warm_job(job_id)
    status=store.problem_judge_bundle_status(c['cid'],pid)
    assert status['ready'] and status['queue']['status']=='succeeded'
    bundle=json.loads(gzip.decompress(object_storage.read_bytes(key)))
    assert len(bundle['testcases'])==1
    assert bundle['testcases'][0]['input_text']=='5 6\n\x00'
    assert bundle['testcases'][0]['output_text']==''
    assert {item['role'] for item in bundle['package_files']}=={'checker','package-resource'}


def test_import_without_active_testcases_does_not_queue_an_unusable_bundle(context):
    c=context
    def deactivate(manifest,files):
        for item in manifest['testcase_sets']:item['is_active']=False
    response=upload(c,mutate_zip(export(c),deactivate),'import')
    assert response.status_code==200,response.text
    pid=response.json()['data']['problem_id']
    status=store.problem_judge_bundle_status(c['cid'],pid)
    assert status['status']=='no_active_testcase_set' and status['queue'] is None


def test_interactive_actor_survives_import_bundle_and_frozen_rejudge(context):
    from app.services import rejudging
    from app.judge_catalog import runtime_profile_id
    c = context
    key = f"contests/{c['cid']}/problems/{c['pid']}/package-files/interactor/dialogue.cpp"
    source = b"// interactive"
    object_storage.write_bytes(key, source)
    store.create_problem_asset(c["cid"], c["pid"], "dialogue.cpp", key, "text/plain",
                               len(source), hashlib.sha256(source).hexdigest(), source_language="cpp20")
    content = export(c)
    response = upload(c, content, "import")
    assert response.status_code == 200, response.text
    pid = response.json()["data"]["problem_id"]
    key = store.warm_problem_judge_bundle(c["cid"], pid)
    bundle = json.loads(gzip.decompress(object_storage.read_bytes(key)))
    with SessionLocal() as db:
        frozen = rejudging.context_snapshot(db, pid)[0]
    assert frozen["interactive"]
    for record in (frozen, bundle):
        actor, = [a for a in record["package_files"] if a["role"] == "interactor"]
        assert actor["original_filename"] == "dialogue.cpp"
        assert actor["runtime_profile_id"] == runtime_profile_id("cpp20")

    def duplicate(manifest, files):
        actor = next(a for a in manifest["assets"] if a["category"] == "package-files/interactor")
        manifest["assets"].append({**actor, "id": "asset-999", "original_filename": "second.cpp"})
    assert upload(c, mutate_zip(content, duplicate)).status_code == 422
