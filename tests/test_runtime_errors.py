import json

import pytest

from app.models import Submission, SubmissionStatus
from app.routers.participant import _participant_submission_payload, _mock_submission_payload
from app.runtime_errors import runtime_reason


@pytest.mark.parametrize("message, code", [
    ("Traceback (most recent call last):\nIndexError: private", "IndexError"),
    ('Exception in thread "main" java.lang.NullPointerException: private\n at Main.private', "NullPointerException"),
    ("terminate called after throwing an instance of 'std::out_of_range'", "std::out_of_range"),
    ("Caught fatal signal 11", "SIGSEGV"),
    ("Caught fatal signal 8", "SIGFPE"),
    ("anything IndexError: private", None),
    ("FakeError: private", None),
    ("IndexError: private" + "x" * 5000, None),
    (None, None),
])
def test_safe_categories(message, code):
    assert runtime_reason(message) == code


@pytest.mark.parametrize("payload", [_participant_submission_payload, _mock_submission_payload])
def test_reason_only_for_runtime_error(payload):
    row = Submission(contest_id="c", division_id="d", problem_id="p", language="python311",
                     status="runtime_error", source_code="private", judge_message="KeyError: private")
    result = payload(row, include_source=False)
    assert result["runtime_reason"] == "KeyError"
    assert result["judge_message"] is None and "private" not in json.dumps(result)
    row = row.model_copy(update={"status": SubmissionStatus.ACCEPTED})
    assert "runtime_reason" not in payload(row, include_source=False)
