import json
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
from app.orm_models import ContestRow, GeneralSessionRow, IdentityAccountRow, JudgeJobActorReceiptRow, JudgeJobRow, StaffAccountRow, TeamSessionRow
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
        "is_service_master": False,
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
        if state.get("suspended"):
            return httpx.Response(401, json={"error": {"code": "account_suspended", "details": {"reason": "운영정책 위반"}}})
        if path == "accounts/by-email":
            email = json.loads(request.content)["email"]
            if email not in {identity["email"], identity.get("membership_email")}:
                return fail(404, "account_not_found")
            return httpx.Response(200, json={"data": identity})
        if path == f"accounts/{identity['account_id']}":
            return httpx.Response(200, json={"data": identity})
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


def test_service_viewer_reads_all_contests_without_local_mutation_rights(browser):
    client, identity, _ = browser
    from app.services import presentation_access

    identity.update(is_service_master=False, permissions=["contest.admin.view"])
    contest = store.create_contest("전체 대회 조회", "ZOJ", "", None, None, None, ContestStatus.DRAFT)
    presentation_access.issue_account(contest.contest_id)
    session = restore(client)
    assert session["operator_session"]["staff"]["is_service_master"] is False
    assert session["operator_session"]["staff"]["service_permissions"] == ["contest.admin.view"]
    auth = authorize(session["access_token"])
    path = f"/api/operator/contests/{contest.contest_id}"
    assert client.get(path + "/dashboard", headers=auth).status_code == 200
    assert client.get(path + "/participants", headers=auth).status_code == 200
    assert client.patch(path + "/settings", headers=auth, json={"title": "변경"}).status_code == 403
    assert client.post(path + "/notices", headers=auth, json={"title": "공지", "body": "내용"}).status_code == 403
    assert client.get(path + "/audit-logs", headers=auth).status_code == 403
    assert client.get(path + "/scoreboard/presentation-account", headers=auth).status_code == 403
    assert client.post(f"/api/auth/general/contests/{contest.contest_id}/participant-preview-session",
        headers=auth, json={"division_id": "unused"}).status_code == 403
    identity["permissions"] = ["contest.admin.view", "audit_log.view"]
    assert client.get(path + "/audit-logs", headers=auth).status_code == 200
    assert client.get(path + "/mail-logs", headers=auth).status_code == 403
    identity["permissions"] = ["contest.admin.view", "mail.logs.view"]
    assert client.get(path + "/mail-logs", headers=auth).status_code == 200
    assert client.get(path + "/audit-logs", headers=auth).status_code == 403
    with SessionLocal() as db:
        assert db.scalar(select(StaffAccountRow).where(StaffAccountRow.email == identity["email"])) is None
    identity["permissions"] = []
    assert client.get(path + "/dashboard", headers=auth).status_code == 401


def test_global_operator_reloads_live_grants_without_becoming_local_author(browser):
    client, identity, _ = browser
    grants = ["contest.admin.view", "contest.create", "contest.delete",
              "contest.owner.assign", "audit_log.view", "access_log.view", "mail.logs.view",
              "notices.create", "judge.server.update"]
    identity["permissions"] = grants
    contests = [store.create_contest(f"전역 조회 {number}", "ZOJ", "", None, None, None, ContestStatus.DRAFT)
                for number in range(2)]
    session = restore(client)
    auth = authorize(session["access_token"])
    staff = client.get("/api/auth/staff/me", headers=auth).json()["data"]
    assert staff["is_service_master"] is False
    assert staff["service_permissions"] == grants
    assert staff["contest_roles"] == staff["contest_scopes"] == {}
    profile = client.get("/api/auth/general/me", headers=auth).json()["data"]
    assert profile["operator_session"]["staff"]["service_permissions"] == grants
    assert profile["operator_session"]["staff"]["contest_roles"] == {}
    assert profile["operator_session"]["staff"]["contest_scopes"] == {}
    for contest in contests:
        prefix = f"/api/operator/contests/{contest.contest_id}"
        division = store.create_contest_division(contest.contest_id, "general", "General")
        problem = store.create_problem(contest.contest_id, division.division_id, "A", "문제", "지문", 1000, 128, {}, 1)
        for suffix in ["/dashboard", "/divisions", "/operators", "/participants", "/notices", "/boards",
                       "/submissions", "/submission-filters", "/judge-history", "/scoreboard/internal",
                       "/problems", "/audit-logs", "/access-logs", "/mail-logs",
                       f"/problems/{problem.problem_id}/testcase-sets",
                       f"/problems/{problem.problem_id}/package-status", f"/problems/{problem.problem_id}/assets"]:
            response = client.get(prefix + suffix, headers=auth)
            assert response.status_code == 200, (suffix, response.text)
        assert client.patch(prefix + "/settings", headers=auth, json={"title": "전역 설정 변경"}).status_code == 403
        # Global service privileges do not assign a contest operational role.
        assert client.post(prefix + "/notices", headers=auth, json={"title": "금지", "body": "본문"}).status_code == 403
        assert client.post(prefix + "/operators", headers=auth,
            json={"email": "no@example.com", "display_name": "금지", "roles": ["master"]}).status_code == 403
        assert client.post(prefix + "/divisions", headers=auth, json={"name": "금지"}).status_code == 403
        assert client.patch(prefix + "/settings", headers=auth, json={"emergency_notice": "금지"}).status_code == 403
        assert client.patch(prefix + "/settings", headers=auth, json={"scoreboard_freeze_mode": "live"}).status_code == 403
        assert client.get(prefix + "/scoreboard/presentation-account", headers=auth).status_code == 403
        assert client.post(prefix + f"/problems/{problem.problem_id}/judge-bundle:warm", headers=auth).status_code == 403
        assert client.post(prefix + f"/problems/{problem.problem_id}/test-submissions", headers=auth,
            json={"language": "cpp17", "source_code": "int main(){}"}).status_code == 403
    # Existing tokens use current Core grants, including removing access immediately.
    identity["permissions"] = ["contest.admin.view"]
    assert client.get("/api/auth/staff/me", headers=auth).json()["data"]["service_permissions"] == ["contest.admin.view"]
    prefix = f"/api/operator/contests/{contests[0].contest_id}"
    assert client.patch(prefix + "/settings", headers=auth, json={"title": "금지"}).status_code == 403
    assert client.get(prefix + "/audit-logs", headers=auth).status_code == 403
    identity["permissions"] = []
    assert client.get("/api/auth/staff/me", headers=auth).status_code == 401
    assert client.get(prefix + "/dashboard", headers=auth).status_code == 401
    with SessionLocal() as db:
        assert db.scalar(select(StaffAccountRow).where(StaffAccountRow.email == identity["email"])) is None


def test_global_view_grants_preserve_only_assigned_local_roles_and_writes(browser):
    client, identity, _ = browser
    own = store.create_contest("직접 출제 대회", "ZOJ", "", None, None, None, ContestStatus.DRAFT)
    other = store.create_contest("다른 대회 조회", "ZOJ", "", None, None, None, ContestStatus.DRAFT)
    with SessionLocal() as db:
        owner = StaffAccountRow(email=f"{uuid4().hex}@example.com", display_name="대회 총괄",
            contest_scopes=json.dumps({own.contest_id: ["contest.*", "contest.owner"]}),
            contest_roles=json.dumps({own.contest_id: ["owner"]}))
        db.add(owner)
        db.flush()
        db.get(ContestRow, own.contest_id).owner_staff_account_id = owner.staff_account_id
        db.commit()
    store.upsert_contest_operator(own.contest_id, identity["email"], "직접 출제자", ["problem_author"])
    divisions = [store.create_contest_division(contest.contest_id, "general", "General") for contest in [own, other]]
    problems = [store.create_problem(contest.contest_id, division.division_id, "A", "문제", "지문", 1000, 128, {}, 1)
                for contest, division in zip([own, other], divisions)]
    identity["permissions"] = ["contest.admin.view"]
    session = restore(client)
    auth = authorize(session["access_token"])
    for endpoint in ["/api/auth/staff/me", "/api/auth/general/me"]:
        payload = client.get(endpoint, headers=auth).json()["data"]
        staff = payload["operator_session"]["staff"] if "operator_session" in payload else payload
        assert staff["is_service_master"] is False
        assert staff["contest_roles"] == {own.contest_id: ["problem_author"]}
        assert staff["service_permissions"] == ["contest.admin.view"]
    for contest, problem, expected in zip([own, other], problems, [200, 403]):
        prefix = f"/api/operator/contests/{contest.contest_id}"
        assert client.get(prefix + "/problems", headers=auth).status_code == 200
        result = client.patch(prefix + f"/problems/{problem.problem_id}", headers=auth, json={"title": "변경"})
        assert result.status_code == expected, result.text
    identity["permissions"] = []
    staff = client.get("/api/auth/staff/me", headers=auth).json()["data"]
    assert staff["service_permissions"] == []
    assert staff["contest_roles"] == {own.contest_id: ["problem_author"]}
    assert client.get(f"/api/operator/contests/{own.contest_id}/dashboard", headers=auth).status_code == 200
    assert client.get(f"/api/operator/contests/{other.contest_id}/dashboard", headers=auth).status_code == 403


def test_global_settings_editor_lists_all_editable_contests_without_view_grant(browser):
    client, identity, _ = browser
    identity["permissions"] = ["contest.update"]
    contest = store.create_contest("설정 편집 전용", "ZOJ", "", None, None, None, ContestStatus.DRAFT)
    session = restore(client)
    auth = authorize(session["access_token"])
    listed = client.get("/api/operator/contests", headers=auth)
    assert listed.status_code == 200
    assert contest.contest_id in {item["contest_id"] for item in listed.json()["data"]}
    prefix = f"/api/operator/contests/{contest.contest_id}"
    assert client.get(prefix + "/dashboard", headers=auth).status_code == 200
    assert client.patch(prefix + "/settings", headers=auth, json={"title": "설정 수정 완료"}).status_code == 200
    assert client.get(prefix + "/participants", headers=auth).status_code == 200


def test_global_contest_editor_operates_all_contests_without_local_role(browser):
    from tests.judging_fixtures import ensure_judging_inputs

    client, identity, _ = browser
    identity["permissions"] = ["contest.update"]
    contests = [store.create_contest(f"전역 운영 {number}", "ZOJ", "", None, None, None, ContestStatus.DRAFT)
                for number in range(2)]
    for contest in contests:
        with SessionLocal() as db:
            owner = StaffAccountRow(email=f"{uuid4().hex}@example.com", display_name="기존 총괄",
                contest_scopes=json.dumps({contest.contest_id: ["contest.*", "contest.owner"]}),
                contest_roles=json.dumps({contest.contest_id: ["owner"]}))
            db.add(owner)
            db.flush()
            db.get(ContestRow, contest.contest_id).owner_staff_account_id = owner.staff_account_id
            db.commit()
    session = restore(client)
    auth = authorize(session["access_token"])
    for contest in contests:
        prefix = f"/api/operator/contests/{contest.contest_id}"
        division = client.post(prefix + "/divisions", headers=auth, json={"name": "새 부문"})
        assert division.status_code == 200, division.text
        division_id = division.json()["data"]["division_id"]
        created = client.post(prefix + "/problems", headers=auth, json={
            "division_id": division_id, "problem_code": "A", "title": "전역 문제", "statement": "문제 내용",
            "time_limit_ms": 1000, "memory_limit_mb": 128, "display_order": 1,
        })
        assert created.status_code == 200, created.text
        problem_id = created.json()["data"]["problem_id"]
        ensure_judging_inputs(problem_id)
        assert client.patch(prefix + f"/problems/{problem_id}", headers=auth, json={"title": "전역 수정"}).status_code == 200
        warmed = client.post(prefix + f"/problems/{problem_id}/judge-bundle:warm", headers=auth)
        assert warmed.status_code == 200, warmed.text
        submitted = client.post(prefix + f"/problems/{problem_id}/test-submissions", headers=auth,
            json={"language": "cpp17", "source_code": "int main(){}"})
        assert submitted.status_code == 200, submitted.text
        assert client.patch(prefix + "/settings", headers=auth, json={
            "scoreboard_freeze_mode": "live", "emergency_notice": "전역 운영 공지",
        }).status_code == 200
        notice = client.post(prefix + "/notices", headers=auth, json={"title": "대회 공지", "body": "본문"})
        assert notice.status_code == 200, notice.text
        notice_id = notice.json()["data"]["contest_notice_id"]
        assert client.patch(prefix + f"/notices/{notice_id}", headers=auth, json={"title": "수정"}).status_code == 200
        assert client.delete(prefix + f"/notices/{notice_id}", headers=auth).status_code == 200
        target = f"{uuid4().hex}@example.com"
        assigned = client.post(prefix + "/operators", headers=auth,
            json={"email": target, "display_name": "대회 운영진", "roles": ["notices_manager"]})
        assert assigned.status_code == 200, assigned.text
        changed = client.patch(prefix + f"/operators/{target}", headers=auth,
            json={"display_name": "운영진 수정", "roles": ["problems_viewer"]})
        assert changed.status_code == 200, changed.text
        assert client.delete(prefix + f"/operators/{target}", headers=auth).status_code == 200
        for route in ["/audit-logs", "/access-logs", "/mail-logs"]:
            assert client.get(prefix + route, headers=auth).status_code == 403
        assert client.post(prefix + "/operators", headers=auth,
            json={"email": target, "display_name": "승격 금지", "roles": ["master"]}).status_code == 403
        assert client.post(prefix + "/owner:transfer", headers=auth, json={"email": target}).status_code == 403
        assert client.request("DELETE", f"/api/admin/contests/{contest.contest_id}", headers=auth,
            json={"confirm_title": contest.title}).status_code == 403
    staff = client.get("/api/auth/staff/me", headers=auth).json()["data"]
    assert staff["contest_roles"] == staff["contest_scopes"] == {}
    assert staff["is_service_master"] is False
    identity["permissions"] = ["contest.admin.view"]
    prefix = f"/api/operator/contests/{contests[0].contest_id}"
    assert client.get(prefix + "/dashboard", headers=auth).status_code == 200
    assert client.post(prefix + "/notices", headers=auth, json={"title": "회수", "body": "금지"}).status_code == 403


@pytest.mark.parametrize("role,grants,allowed", [
    ("audit_viewer", [], False), ("audit_viewer", ["audit_log.view"], False),
    ("audit_viewer", ["audit_log.view", "access_log.view"], False),
    ("audit_viewer", ["audit_log.view", "access_log.view", "mail.logs.view"], True),
    ("participants_manager", [], False), ("participants_manager", ["access_log.view"], True),
])
def test_global_editor_cannot_delegate_independent_log_grants(browser, role, grants, allowed):
    client, identity, _ = browser
    identity["permissions"] = ["contest.update", *grants]
    contest = store.create_contest("독립 로그 배정", "ZOJ", "", None, None, None, ContestStatus.DRAFT)
    with SessionLocal() as db:
        owner = StaffAccountRow(email=f"{uuid4().hex}@example.com", display_name="기존 총괄",
            contest_scopes=json.dumps({contest.contest_id: ["contest.*", "contest.owner"]}),
            contest_roles=json.dumps({contest.contest_id: ["owner"]}))
        db.add(owner)
        db.flush()
        db.get(ContestRow, contest.contest_id).owner_staff_account_id = owner.staff_account_id
        db.commit()
    session = restore(client)
    target = f"{uuid4().hex}@example.com"
    result = client.post(f"/api/operator/contests/{contest.contest_id}/operators", headers=authorize(session["access_token"]),
        json={"email": target, "display_name": "조회 권한 배정", "roles": [role]})
    assert result.status_code == (200 if allowed else 403), result.text
    if not allowed:
        # The locked store check also rejects a direct path around the router.
        from app.services.errors import AppError
        actor = store.get_staff_by_general_access_token(session["access_token"])
        with pytest.raises(AppError) as denied:
            store.upsert_contest_operator(contest.contest_id, target, "직접 요청", [role], actor=actor)
        assert denied.value.status_code == 403


def test_global_editor_preview_creates_only_empty_actor_on_post_and_rechecks_grants(browser):
    client, identity, _ = browser
    identity["permissions"] = ["contest.update"]
    contest = store.create_contest("전역 미리보기", "ZOJ", "", None, None, None, ContestStatus.DRAFT)
    division = store.create_contest_division(contest.contest_id, "general", "General")
    session = restore(client)
    auth = authorize(session["access_token"])
    base = f"/api/auth/general/contests/{contest.contest_id}"
    assert client.get(base + "/participant-preview", headers=auth).status_code == 200
    assert client.post(base + "/participant-preview-session", headers=auth, json={"division_id": uuid4().hex}).status_code == 404
    with SessionLocal() as db:
        assert db.scalar(select(StaffAccountRow).where(StaffAccountRow.email == identity["email"])) is None
    selected = client.post(base + "/participant-preview-session", headers=auth, json={"division_id": division.division_id})
    assert selected.status_code == 200, selected.text
    assert client.post(base + "/participant-preview-session", headers=auth, json={"division_id": division.division_id}).status_code == 200
    assert client.get(base + "/participant-preview", headers=auth).json()["data"]["selected_division_id"] == division.division_id
    with SessionLocal() as db:
        actor = db.scalar(select(StaffAccountRow).where(StaffAccountRow.email == identity["email"]))
        assert actor.is_service_master is False
        assert json.loads(actor.contest_scopes) == json.loads(actor.contest_roles) == {}
    identity["permissions"] = ["contest.admin.view"]
    assert client.get(base + "/participant-preview", headers=auth).status_code == 403
    assert client.post(base + "/participant-preview-session", headers=auth, json={"division_id": division.division_id}).status_code == 403


def test_global_preview_actor_id_collision_does_not_reuse_another_identity(browser):
    client, identity, _ = browser
    identity["permissions"] = ["contest.update"]
    foreign_email = f"{uuid4().hex}@example.com"
    with SessionLocal() as db:
        db.add(StaffAccountRow(staff_account_id=identity["account_id"], email=foreign_email, display_name="다른 계정"))
        db.commit()
    contest = store.create_contest("미리보기 연결 보호", "ZOJ", "", None, None, None, ContestStatus.DRAFT)
    division = store.create_contest_division(contest.contest_id, "general", "General")
    session = restore(client)
    base = f"/api/auth/general/contests/{contest.contest_id}"
    result = client.post(base + "/participant-preview-session", headers=authorize(session["access_token"]),
        json={"division_id": division.division_id})
    assert result.status_code == 403, result.text
    with SessionLocal() as db:
        assert db.get(StaffAccountRow, identity["account_id"]).email == foreign_email
        assert db.scalar(select(StaffAccountRow).where(StaffAccountRow.email == identity["email"])) is None


@pytest.mark.parametrize("grant,allowed", [
    ("audit_log.view", "/audit-logs"), ("access_log.view", "/access-logs"), ("mail.logs.view", "/mail-logs"),
])
def test_global_editor_keeps_each_log_permission_independent(browser, grant, allowed):
    client, identity, _ = browser
    identity["permissions"] = ["contest.update", grant]
    contest = store.create_contest("개별 로그 권한", "ZOJ", "", None, None, None, ContestStatus.DRAFT)
    session = restore(client)
    auth = authorize(session["access_token"])
    for suffix in ["/audit-logs", "/access-logs", "/mail-logs"]:
        response = client.get(f"/api/operator/contests/{contest.contest_id}" + suffix, headers=auth)
        assert response.status_code == (200 if suffix == allowed else 403), response.text
    identity["permissions"] = ["contest.update"]
    assert client.get(f"/api/operator/contests/{contest.contest_id}" + allowed, headers=auth).status_code == 403


def test_editor_cannot_bypass_log_grants_through_a_delegated_staff_manager_role(browser):
    client, identity, _ = browser
    identity["permissions"] = ["contest.update"]
    contest = store.create_contest("재위임 경계", "ZOJ", "", None, None, None, ContestStatus.DRAFT)
    with SessionLocal() as db:
        owner = StaffAccountRow(email=f"{uuid4().hex}@example.com", display_name="총괄",
            contest_scopes=json.dumps({contest.contest_id: ["contest.*", "contest.owner"]}),
            contest_roles=json.dumps({contest.contest_id: ["owner"]}))
        db.add(owner)
        db.flush()
        db.get(ContestRow, contest.contest_id).owner_staff_account_id = owner.staff_account_id
        db.commit()
    session = restore(client)
    auth = authorize(session["access_token"])
    prefix = f"/api/operator/contests/{contest.contest_id}"
    assigned = client.post(prefix + "/operators", headers=auth,
        json={"email": identity["email"], "display_name": "운영자 관리자", "roles": ["staff_manager"]})
    assert assigned.status_code == 200, assigned.text
    identity["permissions"] = []
    assert client.get(prefix + "/operators", headers=auth).status_code == 200
    for roles in [["audit_viewer"], ["participants_manager"], ["master"]]:
        result = client.post(prefix + "/operators", headers=auth,
            json={"email": f"{uuid4().hex}@example.com", "display_name": "우회 금지", "roles": roles})
        assert result.status_code == 403, result.text


def test_scoped_admin_bridge_checks_action_without_implied_reads(browser, monkeypatch):
    client, identity, _ = browser
    key = "core-admin-secret-abcdefghijklmnopqrstuvwxyz"
    monkeypatch.setattr(settings, "core_admin_token", SecretStr(key))
    identity.update(is_service_master=False, permissions=["notices.create"])
    auth = {"Authorization": "Bearer " + key, "X-Core-Admin-Session": COOKIE}
    notices = "/api/admin/service-notices"
    assert client.get(notices, headers=auth).status_code == 403
    result = client.post(notices, headers=auth, json={"title": "즉시 공개", "summary": "요약", "body": "본문"})
    assert result.status_code == 200, result.text
    assert client.patch(notices + "/" + result.json()["data"]["service_notice_id"], headers=auth, json={"title": "수정"}).status_code == 403
    identity["permissions"] = ["notices.view"]
    assert client.get(notices, headers=auth).status_code == 200
    assert client.post(notices, headers=auth, json={"title": "공지", "summary": "요약", "body": "본문"}).status_code == 403
    identity["permissions"] = ["notices.update"]
    assert client.get(notices, headers=auth).status_code == 403
    lookup = client.get(notices + "/lookup?q=즉시", headers=auth)
    [item] = lookup.json()["data"]
    assert item["title"] == "즉시 공개"
    assert set(item) == {"title", "service_notice_id", "published_at"}
    edit = client.patch(notices + "/" + item["service_notice_id"], headers=auth, json={"title": "수정"})
    assert edit.status_code == 200 and "body" not in edit.json()["data"]


def test_notice_author_and_pinned_order(browser, monkeypatch):
    client, identity, _ = browser
    key = "core-admin-secret-abcdefghijklmnopqrstuvwxyz"
    monkeypatch.setattr(settings, "core_admin_token", SecretStr(key))
    identity.update(handle="original", permissions=["notices.create", "notices.view"])
    auth = {"Authorization": "Bearer " + key, "X-Core-Admin-Session": COOKIE}
    path = "/api/admin/service-notices"
    public = "/api/public/service-notices"

    def create(title, pinned):
        response = client.post(path, headers=auth, json={
            "title": title, "summary": "", "body": "본문", "pinned": pinned, "author_handle": "forged",
        })
        assert response.status_code == 200, response.text
        notice = response.json()["data"]
        assert notice["author_handle"] == "original"
        return "/" + notice["service_notice_id"]

    def order(*titles):
        for url, headers in ((public, {}), (path, auth)):
            items = client.get(url, headers=headers).json()["data"]
            assert [(r["title"], r["pin_order"]) for r in items if r["pin_order"]] == list(zip(titles, range(1, len(titles)+1)))
            assert [r["title"] for r in items[:len(titles)]] == list(titles)

    a, b, c = create("A", True), create("B", True), create("C", False)
    order("A", "B")
    assert client.patch(path + a, headers=auth, json={"pinned": False}).status_code == 403
    identity.update(handle="editor", permissions=["notices.view", "notices.update", "notices.delete"])

    def change(suffix, **body):
        return client.patch(path + suffix, headers=auth, json=body)

    assert change(c, pin_move="up").status_code == 409
    assert change(a, pin_move="up").status_code == 409
    assert change(a, pin_move="down", pinned=False).status_code == 422
    assert change(c, pinned=True).status_code == 200
    assert change(a, pin_move="down").status_code == 200
    order("B", "A", "C")
    assert change(c, pin_move="up").status_code == 200
    assert change(a, author_handle="forged", summary="새 요약", emergency=True).status_code == 200
    order("B", "C", "A")
    detail = client.get(public + a).json()["data"]
    assert detail["author_handle"] == "original" and detail["emergency"]
    assert identity["email"] not in json.dumps(detail)
    assert change(c, pinned=False).status_code == 200
    order("B", "A")
    assert client.delete(path + b, headers=auth).status_code == 200
    order("A")
    assert client.delete(path + a, headers=auth).status_code == 200
    assert client.delete(path + c, headers=auth).status_code == 200


def test_email_change_retains_old_contest_membership(browser):
    client, identity, _ = browser
    original = identity["email"]
    contest = store.create_contest("주소 변경 전 대회", "ZOJ", "", None, None, None, ContestStatus.DRAFT)
    store.upsert_contest_operator(contest.contest_id, original, "운영자", protected_master=True)
    identity.update(email=f"{uuid4().hex}@example.com", membership_email=original)
    session = restore(client)
    assert session["account"]["email"] == identity["email"]
    assert any(item["contest"]["contest_id"] == contest.contest_id for item in session["operator_contests"])
    response = client.get(f"/api/operator/contests/{contest.contest_id}/dashboard", headers=authorize(session["access_token"]))
    assert response.status_code == 200, response.text


def test_suspended_common_session_preserves_reason_on_contest_api(browser):
    client, _, state = browser
    session = restore(client)
    with SessionLocal() as db:
        row = db.scalar(select(GeneralSessionRow).where(GeneralSessionRow.access_token_hash == token_hash(session["access_token"])))
        watch = SessionWatch("general_access", row.general_session_id)
    assert session_watch_active(watch)
    state["suspended"] = True
    assert not session_watch_active(watch)
    result = client.get("/api/auth/general/me", headers=authorize(session["access_token"]))
    assert result.status_code == 401
    assert result.json()["error"]["code"] == "account_suspended"
    assert result.json()["error"]["details"]["reason"] == "운영정책 위반"


def test_scoped_owner_assignment_adds_account_without_granting_other_actions(browser, monkeypatch):
    client, identity, _ = browser
    key = "core-admin-secret-abcdefghijklmnopqrstuvwxyz"
    monkeypatch.setattr(settings, "core_admin_token", SecretStr(key))
    identity.update(is_service_master=False, permissions=["contest.owner.assign"])
    contest = store.create_contest("총괄 배정", "ZOJ", "", None, None, None, ContestStatus.DRAFT)
    auth = {"Authorization": "Bearer " + key, "X-Core-Admin-Session": COOKIE}
    base = f"/api/admin/contests/{contest.contest_id}"
    assert client.get("/api/admin/contests", headers=auth).status_code == 403
    assert client.get("/api/admin/contests/lookup", headers=auth).status_code == 200
    result = client.put(base + "/owner", headers=auth, json={"account_id": identity["account_id"]})
    assert result.status_code == 200, result.text
    owner = result.json()["data"]["operators"][-1]
    assert owner["contest_roles"][contest.contest_id] == ["owner"]
    retry = client.put(base + "/owner", headers=auth, json={"account_id": identity["account_id"]})
    assert retry.status_code == 200 and retry.json()["data"]["operators"] == [owner]
    lookup = client.get("/api/admin/contests/lookup", headers=auth).json()["data"]
    assert next(item for item in lookup if item["contest_id"] == contest.contest_id)["owner_name"] == identity["display_name"]
    with SessionLocal() as db:
        assert db.get(ContestRow, contest.contest_id).owner_staff_account_id == owner["staff_account_id"]
        db.get(StaffAccountRow, owner["staff_account_id"]).is_service_master = True
        db.commit()
    second_contest = store.create_contest("다른 대회 배정", "ZOJ", "", None, None, None, ContestStatus.DRAFT)
    second_assignment = client.put(f"/api/admin/contests/{second_contest.contest_id}/owner", headers=auth,
                                   json={"account_id": identity["account_id"]})
    assert second_assignment.status_code == 200, second_assignment.text
    assert second_assignment.json()["data"]["operators"][0]["is_service_master"] is False
    assert client.patch(base, headers=auth, json={"title": "수정"}).status_code == 403
    assert client.request("DELETE", base, headers=auth, json={"confirm_title": contest.title}).status_code == 403


def test_contest_create_scope_cannot_implicitly_assign_an_owner(browser, monkeypatch):
    client, identity, _ = browser
    key = "core-admin-secret-abcdefghijklmnopqrstuvwxyz"
    monkeypatch.setattr(settings, "core_admin_token", SecretStr(key))
    identity.update(is_service_master=False, permissions=["contest.create"])
    auth = {"Authorization": "Bearer " + key, "X-Core-Admin-Session": COOKIE}
    data = {"title": "개별 생성 권한", "organization_name": "ZOJ"}
    assert client.post("/api/admin/contests", headers=auth, json={**data, "operator_email": identity["email"]}).status_code == 403
    result = client.post("/api/admin/contests", headers=auth, json=data)
    assert result.status_code == 200, result.text
    with SessionLocal() as db:
        assert db.get(ContestRow, result.json()["data"]["contest_id"]).owner_staff_account_id is None
    identity["permissions"].append("contest.owner.assign")
    missing = client.post("/api/admin/contests", headers=auth, json={**data, "operator_email": "unknown@example.com"})
    assert missing.status_code == 422


def test_scoped_admin_schedule_edit_uses_existing_confirmed_notice_flow(browser, monkeypatch):
    client, identity, _ = browser
    key = "core-admin-secret-abcdefghijklmnopqrstuvwxyz"
    monkeypatch.setattr(settings, "core_admin_token", SecretStr(key))
    identity.update(is_service_master=False, permissions=["contest.update"])
    instant = now_utc()
    contest = store.create_contest("시간 변경", "ZOJ", "", instant - timedelta(hours=1),
        instant + timedelta(hours=1), instant + timedelta(minutes=30), ContestStatus.RUNNING)
    uri = f"/api/admin/contests/{contest.contest_id}"
    headers = {"Authorization": "Bearer " + key, "X-Core-Admin-Session": COOKIE}
    update = {"end_at": (instant + timedelta(hours=2)).isoformat()}
    preflight = client.patch(uri, headers=headers, json=update)
    assert preflight.status_code == 409 and preflight.json()["error"]["code"] == "change_notice_required"
    assert store.get_contest(contest.contest_id).end_at == contest.end_at
    details = preflight.json()["error"]["details"]
    updated = client.patch(uri, headers=headers, json={**update, "_change_notice": {
        "fingerprint": details["fingerprint"], "title": details["title"], "body": details["body"], "reason": "운영 일정 조정",
    }})
    assert updated.status_code == 200, updated.text
    notice = updated.json()["change_notice"]
    assert contest.contest_id == notice["contest_id"]
    assert notice["created_by_email"] == identity["email"]


def test_sso_restores_identity_and_requires_live_core_master_grant(browser):
    from app.services.editor_bridge import staff as editor_staff
    from app.services.errors import AppError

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
    assert result["operator_session"] is None
    contest = store.create_contest("마스터 검증", "ZOJ", "")
    path = f"/api/operator/contests/{contest.contest_id}/settings"
    assert client.patch(path, headers=auth, json={"title": "권한 없음"}).status_code == 401
    with SessionLocal() as db:
        with pytest.raises(AppError) as denied:
            editor_staff(db, identity["email"], contest.contest_id)
        assert denied.value.status_code == 403
        db.delete(db.scalar(select(StaffAccountRow).where(StaffAccountRow.email == identity["email"])))
        db.commit()
    identity["is_service_master"] = True
    result = client.get("/api/auth/general/me", headers=auth).json()["data"]
    assert result["operator_session"]["access_token"] == session["access_token"]
    assert result["operator_session"]["staff"]["is_service_master"] is True
    assert client.patch(path, headers=auth, json={"title": "Core 마스터 수정"}).status_code == 200
    with SessionLocal() as db:
        assert editor_staff(db, identity["email"], contest.contest_id).is_service_master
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
