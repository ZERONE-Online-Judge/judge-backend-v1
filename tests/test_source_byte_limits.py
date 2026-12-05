"""Real byte-boundary admission and no queued work on rejected sources."""
import json

import pytest
from sqlalchemy import func,select

from app.judge_catalog import ACTIVE_LANGUAGES
from app.orm_models import SubmissionRow,JudgeJobRow
from app.routers.operator import OperatorTestSubmissionRequest
from app.routers.participant import SubmissionCreateRequest
from app.services.errors import AppError
from app.services.store import store,_normalize_source_code
from app.source_limits import MAX_SOURCE_BYTES,require_source_size
from tests.test_contest_permissions import client,context


def source(delta,unicode=False):
    if unicode:
        return '한'*(MAX_SOURCE_BYTES//3)+'a'*(1+delta)
    return 'x'*(MAX_SOURCE_BYTES+delta)


@pytest.mark.parametrize('language',ACTIVE_LANGUAGES)
@pytest.mark.parametrize('delta',[-1,0,1])
def test_all_language_submission_schemas_enforce_utf8_byte_boundary(language,delta):
    text=source(delta,True)
    assert len(text.encode())==MAX_SOURCE_BYTES+delta
    for schema in [SubmissionCreateRequest,OperatorTestSubmissionRequest]:
        if delta<=0:
            assert schema(language=language,source_code=text).source_code==text
        else:
            with pytest.raises(AppError)as error:schema(language=language,source_code=text)
            assert error.value.status_code==422 and error.value.code=='source_code_too_large'


@pytest.mark.parametrize('delta',[-1,0,1])
def test_ascii_source_boundary_and_invalid_unicode(delta):
    text=source(delta)
    if delta<=0:assert require_source_size(text)==text
    else:
        with pytest.raises(AppError):require_source_size(text)
    with pytest.raises(AppError)as error:require_source_size('\ud800')
    assert error.value.code=='source_code_encoding_invalid'


def test_oversize_raw_crlf_source_cannot_shrink_under_the_admission_cap():
    with pytest.raises(AppError):_normalize_source_code('\r\n'*(MAX_SOURCE_BYTES//2)+'x')
    assert _normalize_source_code('a\r\nb\rc')=='a\nb\nc'


def test_direct_store_entries_reject_before_opening_a_database(monkeypatch):
    monkeypatch.setattr(store,'_session',lambda:pytest.fail('Oversize source reached the database'))
    text=source(1)
    calls=[lambda:store.create_submission('c','p','person@example.test','cpp17',text),
           lambda:store.create_operator_test_submission('c','p','cpp17',text),
           lambda:store.create_mock_submission('c','p','cpp17',text)]
    for call in calls:
        with pytest.raises(AppError)as error:call()
        assert error.value.code=='source_code_too_large'


def test_operator_http_uses_actual_one_mib_and_rejects_before_rows(context):
    c=context;url=c['prefix']+f"/problems/{c['problem'].problem_id}/test-submissions"
    headers=c['tokens']['problem_author']
    # The old512KiB character cap is no longer an unrelated platform limit.
    accepted=client.post(url,headers=headers,json={'language':'cpp17','source_code':source(0)})
    assert accepted.status_code==200,accepted.text
    with store._session()as db:
        counts=[db.scalar(select(func.count()).select_from(model))for model in [SubmissionRow,JudgeJobRow]]
    for text in [source(1),source(1,True),'\ud800']:
        body=json.dumps({'language':'cpp17','source_code':text},ensure_ascii=True).encode()
        response=client.post(url,headers={**headers,'content-type':'application/json'},content=body)
        assert response.status_code==422,response.text
    with store._session()as db:
        assert [db.scalar(select(func.count()).select_from(model))for model in [SubmissionRow,JudgeJobRow]]==counts


