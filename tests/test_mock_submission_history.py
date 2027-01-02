"""Persistent mock authorship survives sessions and later judging requesters."""
from datetime import timedelta
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, inspect, select, text
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.models import ContestResourceAccess, ContestStatus, now_utc
from app.orm_models import GeneralSessionRow, JudgeJobRow, SubmissionRow
from app.services import rejudging
from app.services.store import store
from app.services.security import new_session_token, token_hash
from app.settings import settings
from tests.judging_fixtures import ensure_judging_inputs
from test_contest_sso import browser, restore, authorize
from test_participant_access import context, client as legacy_client


def ended_contest():
    now = now_utc()
    contest = store.create_contest('Mock history', 'ZOJ', '', now - timedelta(hours=3),
        now - timedelta(hours=1), now - timedelta(hours=2), status=ContestStatus.ENDED)
    cid = contest.contest_id
    division = store.create_contest_division(cid, 'A', 'General')
    problem = store.create_problem(cid, division.division_id, 'A', 'Problem', '', 1000, 128, {}, 1)
    ensure_judging_inputs(problem.problem_id)
    store.update_contest_settings(cid, problem_access_after_end=ContestResourceAccess.PUBLIC, mock_judging_enabled=True)
    return cid, division, problem


@pytest.fixture
def history(browser, monkeypatch, tmp_path):
    client, identity, state = browser
    monkeypatch.setattr(settings, 'local_object_storage_root', str(tmp_path / 'objects'))
    session = restore(client)
    owner = dict(identity)
    cid, division, problem = ended_contest()
    base = f'/api/contests/{cid}'
    def switch(account):
        identity.clear(); identity.update(account)
    def second_account():
        other = {**owner, 'account_id': uuid4().hex, 'session_id': uuid4().hex,
                 'email': f'{uuid4().hex}@example.com', 'display_name': 'Other'}
        switch(other)
        return other, authorize(restore(client)['access_token'])
    return dict(client=client, identity=identity, state=state, owner=owner,
        auth=authorize(session['access_token']), token=session['access_token'],
        cid=cid, division=division, problem=problem, base=base,
        path=base + '/mock-submissions', create=base + f'/problems/{problem.problem_id}/mock-submissions',
        switch=switch, second_account=second_account)


def create(c, source='print(42)', auth=None):
    response = c['client'].post(c['create'], headers=c['auth'] if auth is None else auth,
        json={'language': 'python314', 'source_code': source})
    assert response.status_code == 200, response.text
    assert 'mock_owner_account_id' not in response.text
    assert c['owner']['account_id'] not in response.text
    return response.json()['data']['submission_id']


def test_history_is_paged_persistent_and_only_detail_returns_own_source(history):
    c = history
    source = 'print("한글")\r\nprint(42)'
    ids = [create(c, source), create(c), create(c)]
    with store._session() as db:
        row = db.get(SubmissionRow, ids[0]); row.status = 'accepted'; row.runtime_ms = 7; row.memory_kb = 1234
        row.compile_message = row.judge_message = 'PRIVATE_TESTCASE_DIAGNOSTIC'
        row.failed_testcase_order = 27; row.subtask_results = [{'private_input': 'PRIVATE_TESTCASE_DIAGNOSTIC'}]
        db.commit()
    response = c['client'].get(c['path'], headers=c['auth'], params={'problem_id': c['problem'].problem_id, 'limit': 2})
    assert response.status_code == 200, response.text
    assert response.headers['cache-control'] == 'private, no-store'
    first = response.json(); assert first['page']['total_count'] == 3 and first['page']['next_cursor']
    second = c['client'].get(c['path'], headers=c['auth'], params={'limit': 2, 'cursor': first['page']['next_cursor']}).json()
    assert [r['submission_id'] for r in first['data'] + second['data']] == list(reversed(ids))
    assert second['page']['next_cursor'] is None
    assert all(r['source_code'] == '' for r in first['data'] + second['data'])
    detail = c['client'].get(c['path'] + '/' + ids[0], headers=c['auth'])
    assert detail.status_code == 200 and detail.headers['cache-control'] == 'private, no-store'
    value = detail.json()['data']
    assert value['source_code'] == source.replace('\r\n', '\n')
    assert value['source_code_length'] == len(value['source_code'].encode())
    assert value['runtime_ms'] == 7 and value['memory_kb'] == 1234
    assert 'PRIVATE_TESTCASE_DIAGNOSTIC' not in detail.text
    assert value['failed_testcase_order'] is None and value['subtask_results'] == []
    # A later browser/session still reads the same database history.
    new_auth = authorize(restore(c['client'])['access_token'])
    assert c['client'].get(c['path'] + '/' + ids[0], headers=new_auth).json()['data']['source_code'] == value['source_code']
    assert c['client'].get(c['path'], headers=new_auth, params={'problem_id': str(uuid4())}).status_code == 404
    assert c['client'].get(c['path'], headers=new_auth, params={'limit': 101}).status_code == 422
    assert c['client'].get(c['path'], headers=new_auth, params={'cursor': '9' * 60}).status_code == 422


def test_other_accounts_cookie_only_and_unissued_tokens_cannot_read_owned_mock(history):
    c = history; sid = create(c)
    other, auth = c['second_account']()
    assert c['client'].get(c['path'], headers=auth).json()['data'] == []
    for suffix in ('', '/status:wait?wait_seconds=0'):
        assert c['client'].get(c['path'] + '/' + sid + suffix, headers=auth).status_code == 404
        assert c['client'].get(c['path'] + '/' + sid + suffix).status_code in (401, 404)
    unissued = new_session_token('general_access', other['email'], 3600,
        {'sso_session_id': other['session_id'], 'sso_account_id': c['owner']['account_id']})
    assert c['client'].get(c['path'], headers=authorize(unissued)).status_code == 401
    c['switch'](c['owner'])
    with store._session() as db:
        session = db.scalar(select(GeneralSessionRow).where(GeneralSessionRow.access_token_hash == token_hash(c['token'])))
        session.revoked_at = now_utc(); db.commit()
    assert c['client'].get(c['path'], headers=c['auth']).status_code == 401


def test_general_to_participant_transition_and_email_change_keep_same_author(history):
    c = history; sid = create(c)
    store.create_participant_team(c['cid'], c['division'].division_id, 'Team', 'Owner', c['owner']['email'], [])
    transition = c['client'].post(f"/api/auth/general/contests/{c['cid']}/participant-session", headers=c['auth'])
    assert transition.status_code == 200, transition.text
    participant = authorize(transition.json()['data']['access_token'])
    assert c['client'].get(c['path'] + '/' + sid, headers=participant).status_code == 200
    next_id = create(c, auth=participant)
    assert c['client'].get(c['path'] + '/' + next_id + '/status:wait?wait_seconds=0', headers=c['auth']).status_code == 200
    # Current display/email/team lookup is not the immutable author key.
    c['identity'].update(email=f'{uuid4().hex}@example.com', membership_email=c['owner']['email'], display_name='Renamed')
    refreshed = authorize(restore(c['client'])['access_token'])
    assert c['client'].get(c['path'] + '/' + sid, headers=refreshed).status_code == 200


def test_retry_and_operator_rejudge_do_not_change_author_or_claim_legacy(history):
    c = history; owned = create(c); anonymous = create(c, auth={})
    staff_id = uuid4().hex
    for sid in (owned, anonymous):
        with store._session() as db:
            row = db.get(SubmissionRow, sid); row.status = 'system_error'
            job = db.scalar(select(JudgeJobRow).where(JudgeJobRow.submission_id == sid)); job.status = 'failed'; db.commit()
        store.retry_system_error_submission(c['cid'], sid, actor_account_id=staff_id)
        with store._session() as db:
            row = db.get(SubmissionRow, sid)
            assert row.mock_owner_account_id == (c['owner']['account_id'] if sid == owned else None)
            row.status = 'accepted'
            job = db.scalar(select(JudgeJobRow).where(JudgeJobRow.submission_id == sid)); job.status = 'succeeded'; db.commit()
    actor = SimpleNamespace(sso_account_id=staff_id, display_name='Rejudge staff', email='staff@example.com')
    rejudging.create(store, c['cid'], submission_id=owned, reason='Retry ownership regression', actor=actor)
    assert store.get_owned_mock_submission(c['cid'], owned, c['owner']['account_id']) is not None
    assert store.get_owned_mock_submission(c['cid'], owned, staff_id) is None
    assert store.get_owned_mock_submission(c['cid'], anonymous, staff_id) is None
    assert store.list_submissions(contest_id=c['cid'], mock_owner_account_id=staff_id)[0] == []
    assert c['client'].get(c['path'] + '/' + anonymous, headers=c['auth']).status_code == 404
    # Legacy anonymous status-only UUID behavior is preserved, without source.
    legacy = c['client'].get(c['path'] + '/' + anonymous + '/status:wait?wait_seconds=0')
    assert legacy.status_code == 200 and legacy.json()['data']['source_code'] == ''


def test_legacy_participant_gets_account_guidance_without_losing_valid_session(context):
    c = context
    store.update_contest_settings(c['cid'], status=ContestStatus.ENDED,
        start_at=now_utc() - timedelta(hours=3), end_at=now_utc() - timedelta(hours=1),
        freeze_at=now_utc() - timedelta(hours=2), mock_judging_enabled=True)
    for auth in (c['legacy'], c['general']):
        result = legacy_client.get(c['base'] + '/mock-submissions', headers=auth)
        assert result.status_code == 403 and result.json()['error']['code'] == 'mock_history_account_required'
    assert legacy_client.get(c['base'] + '/participant-session/me', headers=c['legacy']).status_code == 200


def test_migration_adds_nullable_author_without_guessing_historical_owner(tmp_path):
    path = Path(__file__).parents[1] / 'migrations/versions/0086_mock_submission_owner.py'
    spec = spec_from_file_location('mock_history_migration', path); migration = module_from_spec(spec); spec.loader.exec_module(migration)
    engine = create_engine('sqlite:///' + str(tmp_path / 'old.sqlite3'))
    with engine.begin() as db:
        db.execute(text('CREATE TABLE submissions(submission_id VARCHAR(36),contest_id VARCHAR(36),submitted_at DATETIME,source_code TEXT)'))
        db.execute(text("INSERT INTO submissions VALUES('legacy','contest','2026-12-01','private old code')"))
        migration.op = Operations(MigrationContext.configure(db)); migration.upgrade()
        assert db.execute(text('SELECT source_code,mock_owner_account_id FROM submissions')).one() == ('private old code', None)
        assert 'idx_submissions_mock_owner' in {v['name'] for v in inspect(db).get_indexes('submissions')}
        migration.downgrade()
        assert 'mock_owner_account_id' not in {v['name'] for v in inspect(db).get_columns('submissions')}


def test_same_email_with_another_account_does_not_inherit_history(history):
    c = history; sid = create(c)
    # Email/team membership can be reused; the integrated account ID cannot.
    c['identity'].update(account_id=uuid4().hex, session_id=uuid4().hex)
    other = authorize(restore(c['client'])['access_token'])
    assert c['client'].get(c['path'], headers=other).json()['data'] == []
    assert c['client'].get(c['path'] + '/' + sid, headers=other).status_code == 404


def test_filters_and_current_visibility_preserve_saved_history(history):
    c = history; sid = create(c)
    second = store.create_problem(c['cid'], c['division'].division_id, 'B', 'Second', '', 1000, 128, {}, 2)
    ensure_judging_inputs(second.problem_id)
    created = c['client'].post(c['base'] + f'/problems/{second.problem_id}/mock-submissions',
        headers=c['auth'], json={'language': 'python314', 'source_code': 'print(43)'})
    assert created.status_code == 200
    filtered = c['client'].get(c['path'], headers=c['auth'], params={'problem_id': c['problem'].problem_id}).json()
    assert [v['submission_id'] for v in filtered['data']] == [sid] and filtered['page']['total_count'] == 1
    other_cid, _, _ = ended_contest()
    assert c['client'].get(f'/api/contests/{other_cid}/mock-submissions/{sid}', headers=c['auth']).status_code == 404
    # Turning off new mock judging does not erase an account's past results.
    store.update_contest_settings(c['cid'], mock_judging_enabled=False)
    assert c['client'].get(c['path'] + '/' + sid, headers=c['auth']).status_code == 200
    store.update_contest_settings(c['cid'], problem_access_after_end=ContestResourceAccess.PRIVATE)
    assert c['client'].get(c['path'], headers=c['auth']).status_code == 404
    assert c['client'].get(c['path'] + '/' + sid, headers=c['auth']).status_code == 404
    assert store.get_owned_mock_submission(c['cid'], sid, c['owner']['account_id']).source_code == 'print(42)'


def test_statement_notes_are_account_and_language_scoped(history):
    c = history
    api = c['client']
    path = c['create'].removesuffix('/mock-submissions') + '/notes/ko'
    entry = dict(id='1'*32, quote='입력', start=0, prefix='', suffix='', color='#ffd588', memo='private')
    body = dict(revision=0, entries=[entry])
    auth = c['auth']
    assert api.get(path).status_code == 401
    first = api.put(path, headers=auth, json=body)
    assert first.status_code == 200, first.text
    assert api.put(path, headers=auth, json=body).status_code == 409
    assert api.get(path, headers=auth).json()['data'] == dict(body, revision=1)
    assert api.get(path[:-2]+'en', headers=auth).json()['data']['entries'] == []
    assert api.put(path, headers=auth, json=dict(revision=1, entries=[dict(entry, color="invalid")])).status_code == 422
    _, other = c['second_account']()
    assert api.get(path, headers=other).json()['data']['entries'] == []
    assert api.put(path, headers=other, json=dict(revision=1,entries=[])).status_code == 409
    c["switch"](c["owner"])
    assert api.put(path, headers=auth, json=dict(revision=1, entries=[])).json()['data']['revision'] == 2
