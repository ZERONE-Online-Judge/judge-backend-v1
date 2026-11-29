from datetime import datetime, timedelta, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.orm_models import ContestRow
from app.routers import core_admin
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
