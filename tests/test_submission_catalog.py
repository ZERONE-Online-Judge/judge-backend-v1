from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from app.catalog_migration import migrate
from app.judge_catalog import ACTIVE_LANGUAGES, CATALOG_ID, CATALOG_DIGEST, canonical_language
from app.submission_catalog import current, metadata, require_current, wire
from app.services.errors import AppError
from app.services.store import store
from app.orm_models import SubmissionRow, JudgeJobRow
from app.models import SubmissionStatus
from tests.test_judge_security import database, leased, SECRET
from tests.test_staged_rejudging import finished, create as create_rejudging


def test_current_profile_is_exact_and_python_versions_are_distinct():
    for language in ACTIVE_LANGUAGES:
        row = SimpleNamespace(language=language, language_catalog=CATALOG_ID, language_catalog_digest=CATALOG_DIGEST)
        assert current(row)
        assert metadata(row)["runtime_profile_id"] == CATALOG_ID + ":" + language
        assert metadata(row)["rejudge_allowed"] is True
        assert wire(language)["catalog_digest"] == CATALOG_DIGEST
    assert canonical_language("python313") == "python313"
    assert canonical_language("python3") == "python311"
    assert canonical_language("c17") == "c17"
    assert canonical_language("java17") == "java17"


@pytest.mark.parametrize("catalog,digest", [("legacy-v1", None), (CATALOG_ID, "0"*64), (None,None)])
def test_unknown_or_legacy_provenance_is_never_guessed(catalog,digest):
    row = SimpleNamespace(language="cpp17", language_catalog=catalog, language_catalog_digest=digest)
    saved = metadata(row)
    assert saved["legacy_language"] and not saved["rejudge_allowed"]
    assert saved["rejudge_unavailable_reason"] == "legacy_submission_immutable"
    with pytest.raises(AppError) as error:
        require_current(row)
    assert error.value.code == "legacy_submission_immutable"


def test_additive_migration_freezes_old_receipt_without_relabeling_or_rewriting():
    engine=create_engine("sqlite://")
    with engine.begin() as db:
        db.execute(text("CREATE TABLE submissions(submission_id TEXT PRIMARY KEY,language TEXT,source_code TEXT,status TEXT,runtime_ms INTEGER)"))
        db.execute(text("INSERT INTO submissions VALUES('old','python313','print(7)','accepted',17)"))
        migrate(db)
        migrate(db)
        row=dict(db.execute(text("SELECT * FROM submissions")).mappings().one())
        assert row == {"submission_id":"old","language":"python313","source_code":"print(7)","status":"accepted","runtime_ms":17,"language_catalog":"legacy-v1","language_catalog_digest":None}
        with pytest.raises(IntegrityError,match="legacy_submission_immutable"):
            db.execute(text("UPDATE submissions SET status='waiting' WHERE submission_id='old'"))
        with pytest.raises(IntegrityError,match="legacy_submission_immutable"):
            db.execute(text("UPDATE submissions SET language_catalog=:catalog,language_catalog_digest=:digest WHERE submission_id='old'"),{"catalog":CATALOG_ID,"digest":CATALOG_DIGEST})


def test_partially_added_nullable_catalog_is_also_frozen():
    engine=create_engine('sqlite://')
    with engine.begin() as db:
        db.execute(text('CREATE TABLE submissions(submission_id TEXT PRIMARY KEY,status TEXT,language_catalog TEXT,language_catalog_digest TEXT)'))
        db.execute(text("INSERT INTO submissions VALUES('partial','accepted',NULL,:digest)"),{'digest':CATALOG_DIGEST})
        migrate(db)
        with pytest.raises(IntegrityError,match='legacy_submission_immutable'):
            db.execute(text("UPDATE submissions SET status='waiting' WHERE submission_id='partial'"))


def test_legacy_late_result_and_retry_preserve_original_values(database, leased):
    with database() as db:
        row=db.get(SubmissionRow,'submission')
        row.language_catalog='legacy-v1';row.language_catalog_digest=None
        original=(row.status,row.source_code,row.runtime_ms,row.language)
        db.commit()
    with pytest.raises(AppError,match="") as error:
        store.report_judge_result('job',SECRET,'original-lease',SubmissionStatus.ACCEPTED,None,None,None,99,100)
    assert error.value.code=='legacy_submission_immutable'
    with database() as db:
        row=db.get(SubmissionRow,'submission')
        assert (row.status,row.source_code,row.runtime_ms,row.language)==original
        row.status='system_error';db.get(JudgeJobRow,'job').status='failed';db.commit()
    with pytest.raises(AppError) as error:
        store.retry_system_error_submission('contest','submission')
    assert error.value.code=='legacy_submission_immutable'


@pytest.mark.parametrize('mixed',[False,True])
def test_bulk_rejudging_reports_skipped_legacy_without_rewriting_it(database,finished,mixed):
    with database() as db:
        old=db.get(SubmissionRow,'submission')
        old.language_catalog='legacy-v1';old.language_catalog_digest=None
        db.commit()
        before=(old.status,old.source_code,old.runtime_ms,old.submitted_at)
        if mixed:
            db.add(SubmissionRow(submission_id='new',contest_id='contest',division_id='division',
                   problem_id='problem',language='cpp17',source_code='int main(){}',status='accepted'))
            db.commit()
    if mixed:
        batch=create_rejudging(problem_id='problem')
        assert batch['total']==1 and batch['skipped_legacy']==1
        assert batch['legacy_skip_reason']=='legacy_submission_immutable'
        from app.services.rejudging import detail
        assert detail(store,'contest',batch['rejudging_id'])['items'][0]['submission_id']=='new'
    else:
        with pytest.raises(AppError) as error:
            create_rejudging(problem_id='problem')
        assert error.value.code=='legacy_submission_immutable'
        assert error.value.details['skipped_legacy']==1
    with database() as db:
        old=db.get(SubmissionRow,'submission')
        assert (old.status,old.source_code,old.runtime_ms,old.submitted_at)==before


@pytest.mark.parametrize("filename", ["checker.cxx", "checker.c++", "checker.CPP", "checker.CXX", "checker.C++"])
def test_legacy_cpp_checker_suffixes_keep_explicit_profile_precedence(filename):
    from app.checker_profiles import checker_metadata
    assert checker_metadata(filename)["source_language"]=="cpp17"
    assert checker_metadata(filename,"cpp23")["runtime_profile_id"]==CATALOG_ID+":cpp23"
    with pytest.raises(ValueError):checker_metadata("checker.unknown")
