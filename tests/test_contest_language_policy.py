from importlib import import_module

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from test_participant_preview import client, general_login, headers, preview, real_running, select_division
from test_problem_archives import context, export, upload

from app.database import SessionLocal
from app.judge_languages import DEFAULT_LANGUAGES
from app.models import ContestResourceAccess, ContestStatus
from app.orm_models import ContestRow, JudgeJobRow, ProblemRow, SubmissionRow
from app.services.errors import AppError
from app.services.store import store


def test_settings_validate_persist_and_reset_contest_language_policy(preview):
    c = preview
    owner = headers(general_login("test3@zoj.com"))
    settings_url = f"/api/operator/contests/{c['cid']}/settings"
    dashboard_url = settings_url.removesuffix("settings") + "dashboard"
    assert client.get(dashboard_url, headers=owner).json()["data"]["contest"]["allowed_languages"] is None
    assert client.patch(settings_url, headers=headers(c["sessions"][0]), json={"allowed_languages": ["cpp17"]}).status_code == 403
    for invalid in ([], ["ruby"], ["cpp17", "cpp17"], "cpp17"):
        assert client.patch(settings_url, headers=owner, json={"allowed_languages": invalid}).status_code == 422

    allowed = ["python313", "cpp17"]
    response = client.patch(settings_url, headers=owner, json={"allowed_languages": ["python313", "cpp17"]})
    assert response.status_code == 200, response.text
    assert response.json()["data"]["allowed_languages"] == allowed
    dashboard = client.get(dashboard_url, headers=owner)
    assert dashboard.json()["data"]["contest"]["allowed_languages"] == allowed
    select_division(c)
    workspace = client.get(c["base"] + "/workspace", headers=headers(c["sessions"][0]))
    assert workspace.json()["data"]["contest"]["allowed_languages"] == allowed
    assert workspace.json()["data"]["problems"][0]["allowed_languages"] == list(DEFAULT_LANGUAGES)
    unchanged = client.patch(settings_url, headers=owner, json={"participant_progress_visible": True})
    assert unchanged.json()["data"]["allowed_languages"] == allowed
    reset = client.patch(settings_url, headers=owner, json={"allowed_languages": None})
    assert reset.json()["data"]["allowed_languages"] is None
    with SessionLocal() as db:
        assert db.scalar(sa.select(ContestRow.allowed_languages.is_(None)).where(ContestRow.contest_id == c["cid"])) is True


def test_problem_settings_only_narrow_contest_policy_and_keep_implicit_defaults(preview):
    c = preview
    owner = headers(general_login("test3@zoj.com"))
    prefix = f"/api/operator/contests/{c['cid']}"
    settings_url = prefix + "/settings"
    problems_url = prefix + "/problems"
    existing_url = problems_url + "/" + c["problems"][0].problem_id
    assert client.patch(settings_url, headers=owner, json={"allowed_languages": ["cpp17"]}).status_code == 200
    new_problem = {
        "division_id": c["divisions"][0].division_id, "problem_code": "B", "title": "새 문제",
        "statement": "문제 설명", "time_limit_ms": 1000, "memory_limit_mb": 128, "display_order": 2,
    }
    denied = client.post(problems_url, headers=owner, json=new_problem | {"allowed_languages": ["cpp17", "java8"]})
    assert denied.status_code == 422 and denied.json()["error"]["code"] == "contest_language_not_allowed"
    created = client.post(problems_url, headers=owner, json=new_problem)
    assert created.status_code == 200, created.text
    assert created.json()["data"]["allowed_languages"] == list(DEFAULT_LANGUAGES)
    direct_subset = client.post(problems_url, headers=owner, json=new_problem | {"problem_code": "C", "allowed_languages": ["cpp17"]})
    assert direct_subset.status_code == 200, direct_subset.text
    assert direct_subset.json()["data"]["allowed_languages"] == ["cpp17"]

    unrelated = client.patch(existing_url, headers=owner, json={"title": "제목만 수정"})
    assert unrelated.json()["data"]["allowed_languages"] == list(DEFAULT_LANGUAGES)
    # Older clients may send back the existing list while editing another field.
    assert client.patch(existing_url, headers=owner, json={"allowed_languages": list(DEFAULT_LANGUAGES)}).status_code == 200
    disallowed = client.patch(existing_url, headers=owner, json={"allowed_languages": ["cpp17", "java8"]})
    assert disallowed.status_code == 422 and disallowed.json()["error"]["code"] == "contest_language_not_allowed"
    assert client.patch(existing_url, headers=owner, json={"allowed_languages": ["cpp17"]}).status_code == 200
    assert store.get_problem(c["problems"][0].problem_id).allowed_languages == ["cpp17"]


def test_participant_preview_and_mock_enforce_both_levels_without_affecting_rejudge(preview):
    c = preview
    owner = headers(general_login("test3@zoj.com"))
    prefix = f"/api/operator/contests/{c['cid']}"
    pid = c["problems"][0].problem_id
    store.update_problem(c["cid"], pid, allowed_languages=["cpp17", "pypy3"])
    select_division(c)
    real_running(c)
    endpoint = f"{c['base']}/problems/{pid}/submissions"
    participant = headers(c["real_session"])
    preview_headers = headers(c["sessions"][0])
    source = {"source_code": "return 0"}
    historical = client.post(endpoint, headers=participant, json=source | {"language": "pypy3"})
    assert historical.status_code == 200, historical.text
    historical_id = historical.json()["data"]["submission_id"]

    current = client.patch(prefix + "/settings", headers=owner, json={"allowed_languages": ["cpp17", "python311"]})
    assert current.status_code == 200, current.text
    for session in (participant, preview_headers):
        denied = client.post(endpoint, headers=session, json=source | {"language": "pypy3"})
        assert denied.status_code == 422 and denied.json()["error"]["code"] == "contest_language_not_allowed"
        narrowed = client.post(endpoint, headers=session, json=source | {"language": "python311"})
        assert narrowed.status_code == 422 and narrowed.json()["error"]["code"] == "language_not_allowed"
        accepted = client.post(endpoint, headers=session, json=source | {"language": "cpp17"})
        assert accepted.status_code == 200, accepted.text
    with SessionLocal() as db:
        row = db.get(SubmissionRow, historical_id)
        row.status = "wrong_answer"
        job = db.scalar(sa.select(JudgeJobRow).where(JudgeJobRow.submission_id == historical_id))
        job.status = "succeeded"
        db.commit()
    rejudged = client.post(prefix + "/rejudgings", headers=owner, json={"submission_id": historical_id, "reason": "기존 기록 재채점"})
    assert rejudged.status_code == 200, rejudged.text
    assert rejudged.json()["data"]["total"] == 1 and store.get_submission(historical_id).language == "pypy3"
    operator_url=prefix+f'/problems/{pid}/test-submissions'
    for language,code in [('pypy3','contest_language_not_allowed'),('python311','language_not_allowed')]:
        with SessionLocal() as db:
            before=db.scalar(sa.select(sa.func.count()).select_from(SubmissionRow))
            jobs_before=db.scalar(sa.select(sa.func.count()).select_from(JudgeJobRow))
        denied=client.post(operator_url,headers=owner,json=source|{'language':language})
        assert denied.status_code==422 and denied.json()['error']['code']==code
        with SessionLocal() as db:
            assert db.scalar(sa.select(sa.func.count()).select_from(SubmissionRow))==before
            assert db.scalar(sa.select(sa.func.count()).select_from(JudgeJobRow))==jobs_before
    allowed_operator=client.post(operator_url,headers=owner,json=source|{'language':'cpp17'})
    assert allowed_operator.status_code==200,allowed_operator.text
    assert allowed_operator.json()['data']['language']=='cpp17'

    store.update_contest_settings(c["cid"], status=ContestStatus.ENDED,
        problem_access_after_end=ContestResourceAccess.PUBLIC, mock_judging_enabled=True)
    mock_url = f"{c['base']}/problems/{pid}/mock-submissions"
    denied = client.post(mock_url, json=source | {"language": "pypy3"})
    assert denied.status_code == 422 and denied.json()["error"]["code"] == "contest_language_not_allowed"
    allowed = client.post(mock_url, json=source | {"language": "cpp17"})
    assert allowed.status_code == 200, allowed.text


def test_imported_language_list_stays_intact_and_remains_subject_to_contest_cap(context):
    c = context
    assert store.update_problem(c["cid"], c["pid"], allowed_languages=["cpp17", "python311"]).allowed_languages == ["cpp17", "python311"]
    archive = export(c)
    store.update_contest_settings(c["cid"], allowed_languages=["cpp17"])
    imported = upload(c, archive, "import")
    assert imported.status_code == 200, imported.text
    problem = imported.json()["data"]
    assert problem["allowed_languages"] == ["cpp17", "python311"]
    assert store.get_problem(c["pid"]).allowed_languages == problem["allowed_languages"]
    with pytest.raises(AppError) as error:
        store.create_mock_submission(c["cid"], problem["problem_id"], "python311", "print(2)")
    assert error.value.code == "contest_language_not_allowed"
    assert store.create_mock_submission(c["cid"], problem["problem_id"], "cpp17", "code").language == "cpp17"


def test_python_versions_are_independent_admission_profiles(preview):
    c = preview
    select_division(c)
    pid = c["problems"][0].problem_id
    with SessionLocal() as db:
        db.get(ProblemRow, pid).allowed_languages = ["python313"]
        db.commit()
    assert store.update_contest_settings(c["cid"], allowed_languages=["python313"]).allowed_languages == ["python313"]
    response = client.post(f"{c['base']}/problems/{pid}/submissions", headers=headers(c["sessions"][0]),
        json={"source_code": "print(1)", "language": "python313"})
    assert response.status_code == 200, response.text
    assert response.json()["data"]["language"] == "python313"
    with pytest.raises(AppError) as error:
        store.create_mock_submission(c["cid"], pid, "python311", "print(1)")
    assert error.value.code == "contest_language_not_allowed"
    store.update_contest_settings(c["cid"], allowed_languages=None)
    with pytest.raises(AppError) as error:
        store.create_mock_submission(c["cid"], pid, "python311", "print(1)")
    assert error.value.code == "language_not_allowed"
