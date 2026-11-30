from datetime import datetime, timedelta, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.orm_models import AccessLogRow, ContestDivisionRow, ContestRow, OperationalAuditLogRow, ParticipantTeamRow, StaffAccountRow, TeamMemberRow
from app.routers import core_admin
from app.services import admin_users, core_user_context
from app.settings import settings


PATH = "/api/internal/core-admin/overview"
TOKEN = "contest-admin-bridge-for-isolated-tests"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def test_admin_bridge_is_opt_in_and_exposes_only_operational_summary(monkeypatch, tmp_path):
    engine = create_engine("sqlite:///" + str(tmp_path / "contest-metrics.db"))
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    monkeypatch.setattr(core_admin, "SessionLocal", sessions)
    current = datetime(2026, 11, 29, 5, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(core_admin, "now_utc", lambda: current)
    with sessions.begin() as db:
        for title, status, day, deleted in [
            ("열린 대회", "running", current, None),
            ("예정 대회", "scheduled", current - timedelta(days=1), None),
            ("제외할 대회", "archived", current, current),
        ]:
            db.add(ContestRow(
                title=title, status=status, organization_name="ZOJ",
                overview="private notes", start_at=current,
                end_at=current + timedelta(hours=2), freeze_at=current + timedelta(hours=1),
                created_at=day, deleted_at=deleted,
            ))
    test_app = FastAPI()
    test_app.include_router(core_admin.router, prefix="/api")
    client = TestClient(test_app)
    monkeypatch.setattr(settings, "core_admin_token", None)
    assert client.get(PATH, headers=AUTH).status_code == 503
    monkeypatch.setattr(settings, "core_admin_token", SecretStr(TOKEN))
    assert client.get(PATH).status_code == 401
    assert client.get(PATH, headers={"Authorization": "Bearer invalid"}).status_code == 401
    assert client.get(PATH, headers=AUTH, params={"days": 32}).status_code == 422

    response = client.get(PATH, headers=AUTH, params={"days": 3})
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    value = response.json()["data"]
    assert value["service"] == "contest"
    assert value["window_days"] == 3
    assert value["summary"]["contests"] == 2
    assert value["summary"]["active_contests"] == 1
    assert value["breakdowns"]["contest_status"] == {"running": 1, "scheduled": 1}
    assert value["series"]["contests"] == [
        {"date": "2026-11-27", "count": 0},
        {"date": "2026-11-28", "count": 1},
        {"date": "2026-11-29", "count": 1},
    ]
    assert [row["title"] for row in value["recent"]["contests"]] == ["열린 대회", "예정 대회"]
    assert "private notes" not in response.text
    engine.dispose()


def test_shared_account_context_includes_unenrolled_users_and_public_fields(monkeypatch, tmp_path):
    engine = create_engine("sqlite:///" + str(tmp_path / "users.db"))
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    monkeypatch.setattr(admin_users, "SessionLocal", sessions)
    monkeypatch.setattr(core_user_context, "SessionLocal", sessions)
    monkeypatch.setattr(settings, "core_admin_token", SecretStr(TOKEN))
    email = "member@example.com"
    other = "another@example.com"
    recent = datetime(2026, 11, 29, 5, 30, tzinfo=timezone.utc)
    with sessions.begin() as db:
        db.add(ContestRow(contest_id="event", title="테스트 대회", organization_name="ZOJ", overview="private overview",
                          status="ended", start_at=recent - timedelta(days=1), end_at=recent, freeze_at=recent))
        db.add(ContestDivisionRow(division_id="division", contest_id="event", code="open", name="공개 부문"))
        db.add(ParticipantTeamRow(participant_team_id="team", contest_id="event", division_id="division", team_name="테스트 팀"))
        db.add(TeamMemberRow(contest_id="event", participant_team_id="team", role="leader", name="참가자", email=email.upper()))
        db.add(StaffAccountRow(email=email, display_name="운영자", contest_scopes='{"event":["manage"]}'))
        db.add(AccessLogRow(email=email, contest_id="event", account_scope="participant", event_type="login_success",
                            details='{"private":"not returned"}', contest_title="테스트 대회", created_at=recent))
        db.add(OperationalAuditLogRow(scope="operator", actor_email=email, action="update", method="POST", path="/private",
                                      status_code=200, contest_id="event", created_at=recent))

    test_app = FastAPI()
    test_app.include_router(core_admin.router, prefix="/api")
    client = TestClient(test_app)
    path = "/api/internal/core-admin/user-context"
    assert client.post(path, json={"emails": [email]}).status_code == 401
    assert client.post(path, headers=AUTH, json={"emails": [email, other], "detail": True}).status_code == 422
    batch = client.post(path, headers=AUTH, json={"emails": [email, other]})
    assert batch.status_code == 200, batch.text
    summary = batch.json()["data"]
    assert summary[email] == {"participant_contest_count": 1, "operator_contest_count": 1, "last_activity_at": recent.isoformat()}
    assert summary[other] == {"participant_contest_count": 0, "operator_contest_count": 0, "last_activity_at": None}
    details = client.post(path, headers=AUTH, json={"emails": [email], "detail": True})
    assert details.status_code == 200, details.text
    result = details.json()["data"][email]
    assert result["participations"][0]["team_name"] == "테스트 팀"
    assert result["operator_contests"][0]["contest_title"] == "테스트 대회"
    assert {event["kind"] for event in result["activity"]} == {"access", "operation"}
    assert "private" not in details.text
    engine.dispose()
