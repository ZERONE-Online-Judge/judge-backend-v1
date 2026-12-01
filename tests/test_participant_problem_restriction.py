"""Team and member restrictions leave login and unrelated contest access intact."""

from datetime import timedelta, timezone
import hashlib
import json

import pytest
from sqlalchemy import select

from app.models import ContestResourceAccess, ContestStatus, now_utc
from app.orm_models import ContestRow, OperationalAuditLogRow
from app.services.errors import AppError
from app.services.storage import object_storage
from app.services.store import store
from test_participant_access import client, context


SUBMISSION = {"language": "cpp17", "source_code": "int main() {}"}


def set_restriction(c, restriction, *, member=None):
    path = c["operator"] + (f"/members/{member.team_member_id}" if member else "") + "/problem-restriction"
    response = client.patch(path, headers=c["owner"], json={"problem_restriction": restriction})
    assert response.status_code == 200, response.text
    value = response.json()["data"]
    assert value["problem_restriction"] == restriction
    return value


def assert_restricted(response, code, restriction):
    assert response.status_code == 403, response.text
    error = response.json()["error"]
    assert error["code"] == code
    assert error["details"]["problem_restriction"] == restriction


def pass_scheduled_end_without_refresh(contest_id):
    with store._session() as db:
        contest = db.get(ContestRow, contest_id)
        assert contest.status == ContestStatus.RUNNING
        contest.end_at = now_utc() - timedelta(seconds=1)
        db.commit()


@pytest.mark.parametrize("token_kind", ["legacy", "general"])
def test_team_restrictions_deny_only_the_selected_problem_actions(context, token_kind):
    c = context
    auth = c[token_kind]
    overview = f"/api/public/contests/{c['cid']}"
    problem_path = c["base"] + f"/problems/{c['problem'].problem_id}"
    submit_url = problem_path + "/submissions"
    previous = client.post(submit_url, headers=c["legacy"], json=SUBMISSION)
    assert previous.status_code == 200, previous.text
    submission_id = previous.json()["data"]["submission_id"]
    problem_paths = (
        c["base"] + "/workspace",
        c["base"] + "/problems",
        c["base"] + f"/divisions/{c['division'].division_id}/workspace",
        c["base"] + f"/divisions/{c['division'].division_id}/problems",
        problem_path,
        problem_path + "/assets",
    )

    team = set_restriction(c, "submit_only")
    assert not team["access_blocked"] and not team["withdrawn"]
    for path in problem_paths:
        assert client.get(path, headers=auth).status_code == 200
    assert_restricted(client.post(submit_url, headers=auth, json=SUBMISSION),
        "participant_submission_restricted", "submit_only")
    assert client.get(overview, headers=auth).json()["data"]["problem_restriction"] == "submit_only"

    set_restriction(c, "view_and_submit")
    for path in problem_paths:
        assert_restricted(client.get(path, headers=auth), "participant_problem_view_restricted", "view_and_submit")
        assert client.get(path, headers=c["other"]).status_code == 200
    assert_restricted(client.post(submit_url, headers=auth, json=SUBMISSION),
        "participant_submission_restricted", "view_and_submit")
    for path in ("/notices", "/boards", "/scoreboard", "/submissions", f"/submissions/{submission_id}"):
        assert client.get(c["base"] + path, headers=auth).status_code == 200
    response = client.get(overview, headers=auth)
    assert response.json()["data"]["problem_restriction"] == "view_and_submit"
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["vary"] == "Authorization"
    assert client.get(overview).json()["data"]["problem_restriction"] == "none"
    assert store.get_submission(submission_id) is not None

    issued = client.post(f"/api/auth/general/contests/{c['cid']}/participant-session", headers=c["general"])
    assert issued.status_code == 200, issued.text
    body = issued.json()["data"]
    assert body["problem_restriction"] == "view_and_submit"
    session_auth = {"Authorization": "Bearer " + body["access_token"]}
    session_path = c["base"] + "/participant-session/me"
    assert client.get(session_path, headers=session_auth).json()["data"]["problem_restriction"] == "view_and_submit"
    set_restriction(c, "none")
    assert client.get(session_path, headers=session_auth).json()["data"]["problem_restriction"] == "none"
    assert client.post(submit_url, headers=session_auth, json=SUBMISSION).status_code == 200


def test_member_and_team_restrictions_use_the_stricter_setting(context):
    c = context
    overview = f"/api/public/contests/{c['cid']}"
    set_restriction(c, "view_and_submit", member=c["member"])
    set_restriction(c, "submit_only")
    assert client.get(overview, headers=c["general"]).json()["data"]["problem_restriction"] == "view_and_submit"
    assert client.get(overview, headers=c["legacy"]).json()["data"]["problem_restriction"] == "submit_only"
    set_restriction(c, "none")
    assert client.get(overview, headers=c["general"]).json()["data"]["problem_restriction"] == "view_and_submit"
    assert client.get(overview, headers=c["legacy"]).json()["data"]["problem_restriction"] == "none"
    set_restriction(c, "view_and_submit")
    set_restriction(c, "none", member=c["member"])
    assert client.get(overview, headers=c["general"]).json()["data"]["problem_restriction"] == "view_and_submit"

    # The server checks the latest policy again at the point of insertion.
    for create in (
        lambda: store.create_submission(c["cid"], c["problem"].problem_id, c["emails"][1], "cpp17", "int main(){}"),
        lambda: store.create_mock_submission(c["cid"], c["problem"].problem_id, "cpp17", "int main(){}",
                                            participant_member_email=c["emails"][1]),
    ):
        with pytest.raises(AppError) as error:
            create()
        assert error.value.code == "participant_submission_restricted"


def test_existing_member_signed_assets_recheck_policy_and_keep_public_assets_available(context):
    c = context
    content = b"Statement sample"
    key = f"contests/{c['cid']}/problems/{c['problem'].problem_id}/statement-assets/sample.txt"
    object_storage.write_bytes(key, content)
    store.create_problem_asset(c["cid"], c["problem"].problem_id, "sample.txt", key,
        "text/plain", len(content), hashlib.sha256(content).hexdigest())
    assets_url = c["base"] + f"/problems/{c['problem'].problem_id}/assets"
    participant_link = client.get(assets_url, headers=c["general"]).json()["data"][0]["download_url"]
    assert f"participant_member_id={c['member'].team_member_id}" in participant_link
    public_link = client.get(assets_url).json()["data"][0]["download_url"]
    assert "participant_member_id" not in public_link
    before = client.get(participant_link)
    assert before.content == content and before.headers["cache-control"] == "private, no-store"

    set_restriction(c, "submit_only", member=c["member"])
    assert client.get(participant_link).content == content
    set_restriction(c, "view_and_submit", member=c["member"])
    assert_restricted(client.get(participant_link), "participant_problem_view_restricted", "view_and_submit")
    assert client.get(participant_link.replace(c["member"].team_member_id, c["leader"].team_member_id)).status_code >= 400
    assert client.get(participant_link.split("&participant_member_id=", 1)[0]).status_code >= 400
    assert client.get(public_link).content == content
    set_restriction(c, "none", member=c["member"])
    assert client.get(participant_link).content == content

    set_restriction(c, "view_and_submit", member=c["member"])
    pass_scheduled_end_without_refresh(c["cid"])
    assert client.get(participant_link).content == content
    store.update_contest_settings(c["cid"], problem_access_after_end=ContestResourceAccess.PRIVATE)
    assert client.get(participant_link).status_code == 404


@pytest.mark.parametrize("end_by_status", [False, True])
def test_team_and_member_restrictions_expire_at_end(context, end_by_status):
    c = context
    overview = f"/api/public/contests/{c['cid']}"
    problem = c["base"] + f"/problems/{c['problem'].problem_id}"
    set_restriction(c, "submit_only")
    set_restriction(c, "view_and_submit", member=c["member"])
    store.update_contest_settings(c["cid"], mock_judging_enabled=True,
        problem_access_after_end=ContestResourceAccess.PARTICIPANTS)
    assert_restricted(client.get(problem, headers=c["general"]), "participant_problem_view_restricted", "view_and_submit")
    assert_restricted(client.post(problem + "/submissions", headers=c["legacy"], json=SUBMISSION),
        "participant_submission_restricted", "submit_only")

    if end_by_status:
        store.update_contest_settings(c["cid"], status=ContestStatus.ENDED)
    else:
        pass_scheduled_end_without_refresh(c["cid"])

    # The general session profile must clear restrictions before any endpoint
    # has refreshed a running contest's status in the database.
    profile = client.get("/api/auth/general/me", headers=c["general"]).json()["data"]
    profile_contest = next(item for item in profile["participant_contests"] if item["contest"]["contest_id"] == c["cid"])
    assert_no_participant_restriction(profile_contest)
    assert_no_participant_restriction(
        client.get(c["base"] + "/participant-session/me", headers=c["legacy"]).json()["data"],
    )

    for token_kind in ("legacy", "general"):
        auth = c[token_kind]
        assert client.get(overview, headers=auth).json()["data"]["problem_restriction"] == "none"
        for uri in (problem, problem + "/assets", c["base"] + "/problems", c["base"] + "/workspace"):
            assert client.get(uri, headers=auth).status_code == 200
        mock = client.post(problem + "/mock-submissions", headers=auth, json=SUBMISSION)
        assert mock.status_code == 200, mock.text
        submission_id = mock.json()["data"]["submission_id"]
        assert client.get(c["base"] + f"/mock-submissions/{submission_id}/status:wait?wait_seconds=0",
            headers=auth).status_code == 200

    actual = client.post(problem + "/submissions", headers=c["legacy"], json=SUBMISSION)
    assert actual.status_code == 409
    assert actual.json()["error"]["code"] == "invalid_state_transition"
    assert client.get(problem).status_code == 404
    assert client.post(problem + "/mock-submissions", json=SUBMISSION).status_code == 404

    session_path = f"/api/auth/general/contests/{c['cid']}/participant-session"
    assert_no_participant_restriction(client.post(session_path, headers=c["general"]).json()["data"])
    legacy = client.post(c["base"] + "/participant-login/otp/verify", json={
        "email": c["emails"][0], "otp_code": "", "force_new_session": True,
    })
    assert_no_participant_restriction(legacy.json()["data"])

    roster = client.get(c["operator"], headers=c["owner"]).json()["data"]
    assert roster["problem_restriction"] == "submit_only"
    assert any(item["problem_restriction"] == "view_and_submit" for item in roster["members"])

    store.update_contest_settings(c["cid"], mock_judging_enabled=False)
    assert client.post(problem + "/mock-submissions", headers=c["general"], json=SUBMISSION).status_code == 404
    store.update_contest_settings(c["cid"], problem_access_after_end=ContestResourceAccess.PRIVATE)
    assert client.get(problem, headers=c["general"]).status_code == 404


def assert_no_participant_restriction(payload):
    assert payload["problem_restriction"] == "none"
    assert payload["team"]["problem_restriction"] == "none"
    assert payload["member"]["problem_restriction"] == "none"
    assert all(member["problem_restriction"] == "none" for member in payload["team"]["members"])


def test_real_submission_cannot_cross_scheduled_end_before_insert(context, monkeypatch):
    from app.services import contest_visibility

    c = context
    original = store._participant_submission_rows

    def at_end(db, contest, email):
        end = contest.end_at.replace(tzinfo=timezone.utc)
        monkeypatch.setattr(contest_visibility, "now_utc", lambda: end)
        return original(db, contest, email)

    monkeypatch.setattr(store, "_participant_submission_rows", at_end)
    url = c["base"] + f"/problems/{c['problem'].problem_id}/submissions"
    response = client.post(url, headers=c["legacy"], json=SUBMISSION)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "invalid_state_transition"


def test_management_requires_permission_scopes_and_records_audit(context):
    c = context
    path = c["operator"] + "/problem-restriction"
    assert client.patch(path, json={"problem_restriction": "submit_only"}).status_code == 401
    assert client.patch(path, headers=c["viewer"], json={"problem_restriction": "submit_only"}).status_code == 403
    assert client.patch(path, headers=c["owner"], json={"problem_restriction": "invalid"}).status_code == 422
    other = store.get_team_by_email(c["cid"], c["emails"][2])
    wrong_path = c["operator"] + f"/members/{other.members[0].team_member_id}/problem-restriction"
    assert client.patch(wrong_path, headers=c["owner"], json={"problem_restriction": "submit_only"}).status_code == 404

    set_restriction(c, "submit_only", member=c["member"])
    path = c["operator"] + f"/members/{c['member'].team_member_id}/problem-restriction"
    with store._session() as db:
        row = db.scalars(select(OperationalAuditLogRow).where(
            OperationalAuditLogRow.path == path, OperationalAuditLogRow.status_code == 200,
        )).one()
        assert row.actor_email and row.action == "참가자 문제 제한 설정"
        details = json.loads(row.details)
        assert {"field": "problem_restriction", "old": "none", "new": "submit_only"} in details["changes"]
