from datetime import datetime, timedelta, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.orm_models import (
    AccessLogRow, ContestDivisionRow, ContestRow, CoreJudgeDispatchRow, JudgeJobActorReceiptRow, JudgeJobRow, OperationalAuditLogRow,
    ParticipantTeamRow, ProblemRow, RejudgingItemRow, RejudgingRow, StaffAccountRow, SubmissionRow, TeamMemberRow,
    VerificationTaskRow, VerificationTrialRow,
)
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


def test_judge_actor_bridge_links_owned_dispatches_and_durable_requests(monkeypatch, tmp_path):
    engine = create_engine("sqlite:///" + str(tmp_path / "judge-actors.db"))
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    monkeypatch.setattr(core_admin, "SessionLocal", sessions)
    monkeypatch.setattr(settings, "core_admin_token", SecretStr(TOKEN))
    now = datetime(2026, 11, 29, 5, 30, tzinfo=timezone.utc)
    with sessions.begin() as db:
        db.add(ContestRow(contest_id="event", title="대회", organization_name="ZOJ", overview="",
                          status="running", start_at=now, end_at=now, freeze_at=now))
        db.add(ContestDivisionRow(division_id="division", contest_id="event", code="open", name="일반부"))
        db.add(ProblemRow(problem_id="problem", contest_id="event", division_id="division", problem_code="A",
                          title="문제", statement="", time_limit_ms=1000, memory_limit_mb=256, display_order=1))
        db.add(ParticipantTeamRow(participant_team_id="team", contest_id="event", division_id="division", team_name="팀"))
        db.add(TeamMemberRow(team_member_id="member", contest_id="event", participant_team_id="team",
                            role="leader", name="공개하지 않을 이름", email="Member@Example.COM"))
        db.add(StaffAccountRow(staff_account_id="verifier", display_name="검증 요청자", email="verifier@example.com"))
        submissions = {
            "normal": ("participant", None),
            "operator": ("operator_test", "operator@example.com"),
            "preview": ("participant_preview", "preview@example.com"),
            "verification": ("verification_trial", None),
            "system": ("verification_trial", None),
            "unknown-system": ("verification_trial", None),
            "legacy-agent": ("verification_trial", None),
            "mock": ("mock_judging", None),
            "unregistered": ("operator_test", "not-an-email"),
        }
        for name, (kind, email) in submissions.items():
            db.add(SubmissionRow(
                submission_id=name, contest_id="event", division_id="division", problem_id="problem",
                participant_team_id="team" if name == "normal" else None,
                team_member_id="member" if name == "normal" else None,
                submission_kind=kind, submitted_by_email=email, language="cpp17",
                source_code="private source", status="judging",
            ))
        for index, name in enumerate([*submissions, "rejudge"]):
            db.add(JudgeJobRow(judge_job_id=name + "-job", submission_id="normal" if name == "rejudge" else name,
                               contest_id="event", division_id="division", status="running",
                               queue_position=index, lease_token="live-lease",
                               actor_receipt_id={"normal": "retry-receipt", "operator": "operator-receipt",
                                                 "rejudge": "rejudge-receipt"}.get(name)))
        accounts = {
            "normal": "70300000-0000-4000-8000-000000000001",
            "retry": "70300000-0000-4000-8000-000000000002",
            "operator": "70300000-0000-4000-8000-000000000003",
            "rejudge": "70300000-0000-4000-8000-000000000004",
            "verification": "70300000-0000-4000-8000-000000000005",
        }
        for actor in ("normal", "retry", "operator", "rejudge"):
            job_name = "normal" if actor == "retry" else actor
            db.add(JudgeJobActorReceiptRow(receipt_id=actor + "-receipt",
                                            judge_job_id=job_name + "-job", account_id=accounts[actor]))
        db.add(RejudgingRow(rejudging_id="rejudge", contest_id="event", problem_id="problem", status="running",
                           reason="private reason", scope={}, judge_context={}, context_hash="hash", requested_by_name="검토자",
                           requested_by_email="rejudge@example.com"))
        db.add(RejudgingItemRow(rejudging_item_id="item", rejudging_id="rejudge", submission_id="normal",
                                judge_job_id="rejudge-job", original_result={}, candidate_result={}))
        for name in ("verification", "system", "unknown-system", "legacy-agent"):
            db.add(VerificationTrialRow(submission_id=name, analysis_id=name + "-task", contest_id="event",
                                        problem_id="problem", context_hash="hash", cache_key=name,
                                        artifact_id="artifact", testcase_count=1))
        for name, requester in (("verification", "verifier"), ("system", None), ("legacy-agent", "deleted-staff")):
            db.add(VerificationTaskRow(analysis_id=name + "-task", contest_id="event", problem_id="problem",
                                       goal="private goal", created_by=requester,
                                       requester_account_id=accounts.get(name)))
        for dispatch_id, job_id, lease_token in (
            ("normal-dispatch", "normal-job", "live-lease"),
            ("rejudge-dispatch", "rejudge-job", "live-lease"),
            ("stale-dispatch", "normal-job", "old-lease"),
        ):
            db.add(CoreJudgeDispatchRow(dispatch_id=dispatch_id, job_id=job_id, lease_token=lease_token,
                                        assignment={}, queue="normal"))

    app = FastAPI()
    app.include_router(core_admin.router, prefix="/api")
    client = TestClient(app)
    path = "/api/internal/core-admin/judge-actors"
    request = {
        "source_job_ids": [
            *(name + "-job" for name in submissions), "rejudge-job", "missing-job",
            "normal-receipt", "retry-receipt", "operator-receipt", "rejudge-receipt",
        ],
        "core_job_ids": ["normal-dispatch", "rejudge-dispatch", "stale-dispatch", "missing-dispatch"],
    }
    assert client.post(path, json=request).status_code == 401
    assert client.post(path, headers=AUTH, json={"source_job_ids": ["job"] * 40, "core_job_ids": ["dispatch"]}).status_code == 422
    assert client.post(path, headers=AUTH, json={**request, "email": "operator@example.com"}).status_code == 422
    response = client.post(path, headers=AUTH, json=request)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "private, no-store"
    assert response.json()["data"] == {
        "actor_reference_version": 1,
        "source_jobs": {
            "normal-receipt": {"kind": "person", "account_id": accounts["normal"]},
            "retry-receipt": {"kind": "person", "account_id": accounts["retry"]},
            "operator-receipt": {"kind": "person", "account_id": accounts["operator"]},
            "verification-job": {"kind": "person", "account_id": accounts["verification"]},
            "system-job": {"kind": "system"},
            "rejudge-receipt": {"kind": "person", "account_id": accounts["rejudge"]},
        },
        "core_jobs": {
            "normal-dispatch": {"kind": "person", "account_id": accounts["retry"]},
            "rejudge-dispatch": {"kind": "person", "account_id": accounts["rejudge"]},
        },
    }
    engine.dispose()
