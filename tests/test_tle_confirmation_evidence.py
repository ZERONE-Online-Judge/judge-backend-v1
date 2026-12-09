"""Agent 0.4.2 confirmation evidence must not turn a genuine TLE into SE."""
import copy
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from app import scoring
from app.orm_models import VerificationExecutionRow
from app.services import editor_judging, verification_execution as execution
from app.services.store import store
from test_verification_execution import case, context, finish, progress, setup


@pytest.fixture
def confirmed():
    # Captured numeric-only agent output; no source, test input or credentials.
    return json.loads((Path(__file__).parent / "fixtures/tle_confirmation.json").read_text())


def test_confirmed_tle_measurements_survive_strict_validation_and_ioi_merge(confirmed):
    saved = editor_judging.case_result_value(confirmed)
    for field in ("initial_attempt", "confirmation_attempt", "confirmation_affinity"):
        assert saved[field] == confirmed[field]
    snapshot = {"testcase_orders": [51]}
    merged = scoring.merge_evidence(snapshot, [], [confirmed])
    assert merged[0]["confirmation_attempt"] == confirmed["confirmation_attempt"]
    assert scoring.merge_evidence(snapshot, merged, [confirmed]) == merged


@pytest.mark.parametrize("field,value", [
    ("cpu_runtime_ms", -1), ("runtime_ms", 86400001), ("wall_limit_ms", "3000"),
    ("memory_kb", True), ("guest_cpu", -1), ("isolate_box_id", 1.5),
    ("cpu_seconds", True), ("cpu_seconds", "1.1"), ("wall_seconds", float("inf")),
    ("wall_seconds", float("nan")), ("cpu_limit_seconds", 86401),
    ("status", "judging"), ("timeout_origin", "arbitrary"),
    ("timing_source", "arbitrary"), ("timing_status", "arbitrary"),
    ("source_code", "not measurement evidence"),
])
@pytest.mark.parametrize("attempt", ["initial_attempt", "confirmation_attempt"])
def test_nested_measurements_remain_bounded_and_strict(confirmed, attempt, field, value):
    confirmed[attempt][field] = value
    with pytest.raises(ValidationError):
        editor_judging.case_result_value(confirmed)


def test_confirmation_metadata_does_not_override_the_final_verdict(confirmed):
    confirmed["final_status"] = "accepted"
    confirmed["confirmation_attempt"]["status"] = "accepted"
    assert editor_judging.case_result_value(confirmed)["final_status"] == "accepted"
    confirmed["confirmation_affinity"] = "arbitrary"
    with pytest.raises(ValidationError):
        editor_judging.case_result_value(confirmed)


def test_full_58_case_run_accepts_confirmed_tle_progress_and_terminal_retry(context, confirmed):
    sid, job = setup(context, 58)
    rows = [case(index) for index in range(1, 59)]
    rows[50] = confirmed
    stripped = [{key: value for key, value in row.items() if key != "output_base64"} for row in rows]
    assert progress(job, stripped[:50]).status_code == 200
    response = progress(job, stripped[:51])
    assert response.status_code == 200, response.text
    assert store.get_submission(sid).progress_current == 51
    for values in (rows, stripped):
        response = finish(job, values, "time_limit_exceeded", 51)
        assert response.status_code == 200, response.text
    saved_submission = store.get_submission(sid)
    assert saved_submission.status == "time_limit_exceeded"
    assert saved_submission.progress_current == saved_submission.progress_total == 58
    with context["sessions"]() as db:
        saved = db.get(VerificationExecutionRow, sid)
        assert saved.full_suite_complete and len(saved.results) == 58
        assert saved.results[50]["confirmation_attempt"] == confirmed["confirmation_attempt"]
        assert execution.expectation_matches("time_limit_exceeded", saved_submission.status, saved)
    detail = execution.case_detail(context["cid"], context["pid"], sid, 51)
    assert detail["actual"]["text"] == ""
    assert "confirmation_attempt" not in detail  # Private CPU/box identity stays internal.
    changed = copy.deepcopy(rows)
    changed[50]["confirmation_attempt"]["guest_cpu"] += 1
    assert finish(job, changed, "time_limit_exceeded", 51).status_code == 422
