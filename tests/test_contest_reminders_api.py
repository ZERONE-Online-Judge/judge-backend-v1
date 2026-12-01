import json
import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.main import app
from app.models import ContestStatus
from app.orm_models import ContestDivisionRow, ContestRow, ParticipantTeamRow, StaffAccountRow, TeamMemberRow
from app.routers import public
from app.services import sso_client
from app.services.store import OPERATOR_TEST_TEAM_PREFIX
from app.settings import Settings, settings


PATH = "/api/public/contest-reminders"
NOW = datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc)
SECRET = "contest-reminder-test-key-abcdefghijklmnopqrstuvwxyz"
COOKIE = "opaque-reminder-test-session"


@pytest.fixture
def reminder_sessions(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'reminders.sqlite3'}", connect_args={"check_same_thread": False})
    try:
        Base.metadata.create_all(engine)
        sessions = sessionmaker(bind=engine)
        monkeypatch.setattr(public.store, "_session", sessions)
        yield sessions
    finally:
        engine.dispose()


@pytest.fixture
def reminder_app(monkeypatch):
    identity = {
        "account_id": uuid4().hex,
        "session_id": uuid4().hex,
        "email": f"{uuid4().hex}@example.com",
        "display_name": "참가자",
        "expires_at": int((NOW + timedelta(hours=1)).timestamp()),
    }
    calls = []
    state = {"offline": False}

    def sso_server(request):
        assert request.url.path == "/api/services/contest/session"
        assert request.headers["Authorization"] == f"Bearer {SECRET}"
        token = json.loads(request.content)["session_token"]
        calls.append(token)
        if state["offline"]:
            raise httpx.ConnectError("offline", request=request)
        if token == COOKIE:
            return httpx.Response(200, json={"data": identity})
        return httpx.Response(401, json={"error": {"code": "authentication_required"}})

    monkeypatch.setattr(settings, "sso_api_url", "http://sso.internal/api")
    monkeypatch.setattr(settings, "sso_client_secret", SecretStr(SECRET))
    monkeypatch.setattr(public, "now_utc", lambda: NOW)
    with httpx.Client(transport=httpx.MockTransport(sso_server)) as connection:
        monkeypatch.setattr(sso_client, "_http", lambda: connection)
        with TestClient(app, base_url="https://contest.zoj.kr") as client:
            yield client, identity, calls, state


def read_reminders(client, origin=None, cookie=COOKIE):
    headers = {}
    if origin is not None:
        headers["Origin"] = origin
    if cookie is not None:
        headers["Cookie"] = f"{sso_client.COOKIE}={cookie}"
    return client.get(PATH, headers=headers)


def register_contest(db, label, minutes, email, *, status=ContestStatus.OPEN, end_minutes=120,
                     team_name="Team", withdrawn=False, team_blocked=False, member_blocked=False,
                     deleted=False, visibility="private", join=True):
    start, end = NOW + timedelta(minutes=minutes), NOW + timedelta(minutes=end_minutes)
    contest = ContestRow(title=label, organization_name="ZOJ", overview="", status=status.value,
                         start_at=start, end_at=end, freeze_at=end, visibility=visibility,
                         deleted_at=NOW if deleted else None)
    db.add(contest)
    db.flush()
    if join:
        division = ContestDivisionRow(contest_id=contest.contest_id, code="GEN", name="General")
        db.add(division)
        db.flush()
        team = ParticipantTeamRow(contest_id=contest.contest_id, division_id=division.division_id,
                                  team_name=team_name, status="invited", withdrawn=withdrawn,
                                  access_blocked=team_blocked)
        db.add(team)
        db.flush()
        db.add(TeamMemberRow(contest_id=contest.contest_id, participant_team_id=team.participant_team_id,
                             role="leader", name="Participant", email=email, access_blocked=member_blocked))
    return {"contest_id": contest.contest_id, "title": label, "start_at": start.isoformat(), "end_at": end.isoformat()}


def test_only_open_or_live_contests_for_eligible_members_are_returned(reminder_app, reminder_sessions):
    client, identity, calls, _ = reminder_app
    email = identity["email"]
    with reminder_sessions.begin() as db:
        upcoming = register_contest(db, "Exactly one hour", 60, email.upper())
        live = register_contest(db, "In progress", -20, email, status=ContestStatus.RUNNING)
        started = register_contest(db, "Just started", 0, email, status=ContestStatus.SCHEDULED)
        register_contest(db, "Too early", 60 + 1 / 60, email)
        register_contest(db, "Unpublished", 42, email, status=ContestStatus.SCHEDULED)
        register_contest(db, "Draft", 20, email, status=ContestStatus.DRAFT)
        register_contest(db, "Unconfirmed schedule", 20, email, status=ContestStatus.SCHEDULE_TBD)
        register_contest(db, "Ended", -10, email, status=ContestStatus.ENDED)
        register_contest(db, "Reached end", -10, email, end_minutes=0)
        register_contest(db, "Withdrawn", 25, email, withdrawn=True)
        register_contest(db, "Blocked team", 25, email, team_blocked=True)
        register_contest(db, "Blocked member", 25, email, member_blocked=True)
        register_contest(db, "Test team", 25, email, team_name=OPERATOR_TEST_TEAM_PREFIX + "Team")
        register_contest(db, "Removed", 25, email, deleted=True)
        register_contest(db, "Public unrelated", 25, f"another-{email}", visibility="public")
        operated = register_contest(db, "Staff only", 10, email, join=False)
        db.add(StaffAccountRow(email=email, display_name="운영진",
                               contest_scopes=json.dumps({operated["contest_id"]: ["contest.*"]})))

    response = read_reminders(client, "https://editor.zoj.kr")
    assert response.status_code == 200
    assert calls == [COOKIE]
    data = response.json()["data"]
    assert data["items"] == [live, started, upcoming]
    assert data["server_time"] == NOW.isoformat()
    assert re.fullmatch(r"[a-f0-9]{64}", data["viewer"])
    for private_value in (identity["session_id"], identity["account_id"], identity["email"], COOKIE):
        assert private_value not in response.text
    assert read_reminders(client).json()["data"]["viewer"] == data["viewer"]
    identity.update(email=f"{uuid4().hex}@example.com", membership_email=email)
    assert read_reminders(client).json()["data"]["items"] == [live, started, upcoming]
    identity["session_id"] = uuid4().hex
    assert read_reminders(client).json()["data"]["viewer"] != data["viewer"]


def test_cors_allows_each_zoj_service_and_rejects_other_origins_before_sso(reminder_app):
    client, _, calls, _ = reminder_app
    for allowed in ("https://zoj.kr", "https://www.zoj.kr", "https://contest.zoj.kr",
                    "https://editor.zoj.kr", "https://problems.zoj.kr", "https://admin.zoj.kr"):
        response = read_reminders(client, allowed)
        assert response.status_code == 200
        assert response.headers["Access-Control-Allow-Origin"] == allowed
        assert response.headers["Access-Control-Allow-Credentials"] == "true"
        assert response.headers["Cache-Control"] == "private, no-store"
        assert {"Cookie", "Origin"} <= {part.strip() for part in response.headers["Vary"].split(",")}
    calls.clear()
    for rejected in ("https://sso.zoj.kr", "https://editor.zoj.kr.example", "http://localhost:5173", "null"):
        response = read_reminders(client, rejected)
        assert response.status_code == 403
        assert "Access-Control-Allow-Origin" not in response.headers
        assert "data" not in response.json()
    assert calls == []


def test_preflight_applies_reminder_origins_without_altering_other_routes(reminder_app):
    client, _, calls, _ = reminder_app
    origin = "https://editor.zoj.kr"
    allowed = client.options(PATH, headers={"Origin": origin, "Access-Control-Request-Method": "GET"})
    assert allowed.status_code == 200
    assert allowed.headers["Access-Control-Allow-Origin"] == origin
    assert allowed.headers["Access-Control-Allow-Credentials"] == "true"
    assert allowed.headers["Access-Control-Allow-Methods"] == "GET"
    rejected = client.options(
        PATH, headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "GET"}
    )
    assert rejected.status_code == 400
    assert "Access-Control-Allow-Origin" not in rejected.headers
    health = client.get("/api/health", headers={"Origin": "http://localhost:5173"})
    assert health.headers["Access-Control-Allow-Origin"] == "http://localhost:5173"
    assert calls == []


def test_anonymous_expired_and_unavailable_sso_do_not_expose_reminders(reminder_app):
    client, identity, calls, state = reminder_app
    empty = {"items": [], "viewer": None, "server_time": NOW.isoformat()}
    assert read_reminders(client, cookie=None).json()["data"] == empty
    assert calls == []
    assert read_reminders(client, cookie="old-login").json()["data"] == empty
    identity["expires_at"] = int(NOW.timestamp())
    assert read_reminders(client).json()["data"] == empty
    state["offline"] = True
    unavailable = read_reminders(client, "https://editor.zoj.kr")
    assert unavailable.status_code == 503
    assert unavailable.headers["Cache-Control"] == "private, no-store"
    assert "data" not in unavailable.json()


def test_reminder_origin_overrides_require_explicit_secure_origins():
    config = Settings(_env_file=None, contest_reminder_origins=" http://localhost:5173/ ,http://localhost:5173 ")
    assert config.contest_reminder_allowed_origins == ("http://localhost:5173",)
    for insecure_origin in ("*", "http://zoj.kr", "https://sso.zoj.kr", "https://zoj.kr/contest"):
        with pytest.raises(ValueError, match="explicit ZOJ service origins"):
            Settings(_env_file=None, app_env="production", contest_reminder_origins=insecure_origin)
