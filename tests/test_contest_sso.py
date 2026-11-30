import time
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select

from app.database import SessionLocal
from app.main import app
from app.models import ContestResourceAccess, ContestStatus, now_utc
from app.orm_models import GeneralSessionRow, IdentityAccountRow, JudgeJobActorReceiptRow, JudgeJobRow, StaffAccountRow, TeamSessionRow
from app.services import sso_client
from app.services.security import new_session_token, token_hash
from app.services.session_events import SessionWatch, session_watch_active
from app.services.store import store
from app.settings import settings


ORIGIN = "http://testserver"
COOKIE = "common-test-session"
SECRET = "contest-connection-test-key-abcdefghijklmnopqrstuvwxyz"


@pytest.fixture
def browser(monkeypatch):
    identity = {
        "account_id": uuid4().hex,
        "email": f"{uuid4().hex}@example.com",
        "display_name": "공통 계정",
        "handle": "common_id",
        "session_id": uuid4().hex,
        "expires_at": int(time.time()) + 3600,
        "is_service_master": True,
    }
    state = {"valid": True, "linked": False, "available": True}

    def fail(status, code):
        return httpx.Response(status, json={"error": {"code": code}})

    def central(request):
        if not state["available"]:
            raise httpx.ConnectError("offline", request=request)
        if request.headers.get("Authorization") != f"Bearer {SECRET}":
            return fail(401, "client_unauthorized")
        path = request.url.path.removeprefix("/api/services/contest/")
        if not state["valid"] or (path.endswith("/introspect") and not state["linked"]):
            return fail(401, "authentication_required")
        if path == "session":
            assert COOKIE.encode() in request.content
            if state.get("requires_handle") and not identity["handle"]:
                return fail(401, "authentication_required")
            state["linked"] = True
        if path == "logout":
            assert COOKIE.encode() in request.content
            state["valid"] = False
            return httpx.Response(200, json={"data": {"revoked": True}})
        assert path in ("session", f"sessions/{identity['session_id']}/introspect")
        return httpx.Response(200, json={"data": identity})

    monkeypatch.setattr(settings, "sso_api_url", "http://sso.internal/api")
    monkeypatch.setattr(settings, "sso_client_secret", SecretStr(SECRET))
    monkeypatch.setattr(settings, "public_base_url", ORIGIN)
    with httpx.Client(transport=httpx.MockTransport(central)) as connection:
        monkeypatch.setattr(sso_client, "_http", lambda: connection)
        with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as client:
            client.cookies.set(sso_client.COOKIE, COOKIE, domain="testserver.local")
            yield client, identity, state


def restore(client, token=None, path="/api/auth/general/sso"):
    result = client.post(path, headers={"Authorization": "Bearer " + token} if token else {})
    assert result.status_code == 200, result.text
    return result.json()["data"]


def authorize(token):
    return {"Authorization": "Bearer " + token}


def test_sso_restores_canonical_identity_and_uses_local_staff_authorization(browser):
    client, identity, _ = browser
    session = restore(client)
    assert session["account"] == {
        "account_id": identity["account_id"],
        "email": identity["email"],
        "display_name": identity["display_name"],
        "handle": identity["handle"],
    }
    assert session["refresh_token"] == ""
    assert session["operator_session"] is None
    assert session["participant_contests"] == []
    assert session["operator_contests"] == []
    auth = authorize(session["access_token"])
    assert client.get("/api/auth/staff/me", headers=auth).status_code == 401
    with SessionLocal() as db:
        assert db.scalar(select(IdentityAccountRow).where(IdentityAccountRow.email == identity["email"])) is None
        db.add(StaffAccountRow(email=identity["email"], display_name="대회 담당자", is_service_master=True))
        db.commit()
    identity["is_service_master"] = False
    identity["display_name"] = "갱신한 공통 이름"
    result = client.get("/api/auth/general/me", headers=auth).json()["data"]
    assert result["account"]["display_name"] == "갱신한 공통 이름"
    assert result["operator_session"]["access_token"] == session["access_token"]
    assert result["operator_session"]["staff"]["is_service_master"] is True
    assert store.get_staff_by_general_access_token(session["access_token"]).sso_account_id == identity["account_id"]
    assert "sso_account_id" not in result["operator_session"]["staff"]


def test_public_mock_judging_records_only_active_verified_bearer_actor(browser):
    client, identity, _ = browser
    session = restore(client)
    assert session["participant_contests"] == []
    now = now_utc()
    contest = store.create_contest(
        "SSO public mock", "ZOJ", "Mock judging example",
        now - timedelta(hours=3), now - timedelta(hours=1), now - timedelta(hours=2),
        status=ContestStatus.ENDED,
    )
    cid = contest.contest_id
    division = store.create_contest_division(cid, "A", "General")
    problem = store.create_problem(cid, division.division_id, "A", "Sample", "Sample", 1000, 128, None, 1)
    pid = problem.problem_id
    tests = store.create_testcase_set(cid, pid, True)
    store.add_testcase(cid, pid, tests.testcase_set_id, 1, "fixture.in", "fixture.out", "a" * 64, "b" * 64, None, None)
    store.update_contest_settings(cid, problem_access_after_end=ContestResourceAccess.PUBLIC, mock_judging_enabled=True)
    path = f"/api/contests/{cid}/problems/{pid}/mock-submissions"

    def recorded_actor(token=None):
        response = client.post(path, headers=authorize(token) if token else {},
                               json={"language": "cpp17", "source_code": "int main() {}"})
        assert response.status_code == 200, response.text
        assert identity["account_id"] not in response.text
        sid = response.json()["data"]["submission_id"]
        with SessionLocal() as db:
            job = db.scalar(select(JudgeJobRow).where(JudgeJobRow.submission_id == sid))
            receipt = db.get(JudgeJobActorReceiptRow, job.actor_receipt_id) if job.actor_receipt_id else None
            return receipt.account_id if receipt else None

    assert recorded_actor() is None  # A shared SSO cookie is not the request bearer.
    token = session["access_token"]
    assert recorded_actor(token) == identity["account_id"]
    unissued = new_session_token(
        "general_access", identity["email"], 3600,
        {"sso_session_id": identity["session_id"], "sso_account_id": identity["account_id"]},
    )
    assert recorded_actor(unissued) is None
    with SessionLocal.begin() as db:
        local = db.scalar(select(GeneralSessionRow).where(GeneralSessionRow.access_token_hash == token_hash(token)))
        local.revoked_at = now
    assert recorded_actor(token) is None


def test_sso_handle_enrollment_precedes_contest_restore(browser):
    client, identity, state = browser
    identity["handle"] = None
    state["requires_handle"] = True

    pending = client.post("/api/auth/general/sso")
    assert pending.status_code == 401
    assert pending.json()["error"]["code"] == "authentication_required"
    assert not state["linked"]

    identity["handle"] = "new_participant"
    session = restore(client)
    assert session["account"]["handle"] == "new_participant"
    assert session["participant_contests"] == []
    assert session["operator_session"] is None
    assert client.cookies.get(sso_client.COOKIE) == COOKIE


def test_sso_refresh_reuses_a_projection_and_revokes_all_sibling_tabs(browser):
    client, _, state = browser
    first = restore(client)["access_token"]
    other_tab = restore(client)["access_token"]
    assert first != other_tab
    assert restore(client, first, "/api/auth/general/refresh")["access_token"] == first
    assert client.get("/api/auth/general/me", headers=authorize(other_tab)).status_code == 200
    with SessionLocal() as db:
        row = db.scalar(select(GeneralSessionRow).where(GeneralSessionRow.access_token_hash == token_hash(other_tab)))
        watch = SessionWatch("general_access", row.general_session_id)
    assert session_watch_active(watch)
    state["valid"] = False
    assert not session_watch_active(watch)
    for token in (first, other_tab):
        assert client.get("/api/auth/general/me", headers=authorize(token)).status_code == 401


def test_sso_mode_requires_trusted_browser_origin_and_rejects_local_credentials(browser):
    client, identity, state = browser
    assert client.post("/api/auth/general/sso", headers={"Origin": "http://elsewhere.example"}).status_code == 403
    assert client.get("/api/auth/logout").status_code == 405
    assert client.post("/api/auth/general/otp/request", json={"email": identity["email"]}).status_code == 409
    assert client.post("/api/editor/auth/profile", json={"display_name": "local profile"}).status_code == 409
    legacy = new_session_token("general_access", identity["email"], 3600)
    assert client.get("/api/auth/general/me", headers=authorize(legacy)).status_code == 401
    assert not state["linked"]
    issued = restore(client)
    state["available"] = False
    assert client.get("/api/auth/general/me", headers=authorize(issued["access_token"])).status_code == 503
    assert client.post("/api/auth/general/logout").status_code == 503
    assert client.cookies.get(sso_client.COOKIE) == COOKIE
    state["available"] = True
    logout = client.post("/api/auth/general/logout")
    assert logout.status_code == 200, logout.text
    assert logout.json()["data"] == {"revoked": True}
    assert client.cookies.get(sso_client.COOKIE) is None
    assert not state["valid"]


def test_sso_participant_session_keeps_contest_membership_and_central_revocation(browser):
    client, identity, state = browser
    contest = store.create_contest(
        "SSO contest", "ZOJ", "Test", now_utc() + timedelta(days=1), status=ContestStatus.DRAFT,
    )
    division = store.create_contest_division(contest.contest_id, "A", "General")
    team = store.create_participant_team(
        contest.contest_id, division.division_id, "Test team", "Leader", identity["email"], [],
    )
    parent = restore(client)["access_token"]
    response = client.post(f"/api/auth/general/contests/{contest.contest_id}/participant-session", headers=authorize(parent))
    assert response.status_code == 200, response.text
    session = response.json()["data"]
    assert session["team"]["participant_team_id"] == team.participant_team_id
    token = session["access_token"]
    with SessionLocal() as db:
        row = db.scalar(select(TeamSessionRow).where(TeamSessionRow.access_token_hash == token_hash(token)))
        assert row.sso_session_id == identity["session_id"]
        watch = SessionWatch("participant_access", row.team_session_id)
    assert session_watch_active(watch)
    assert store.get_participant_by_access_token(contest.contest_id, token)
    state["valid"] = False
    assert not session_watch_active(watch)
    assert store.get_participant_by_access_token(contest.contest_id, token) is None
