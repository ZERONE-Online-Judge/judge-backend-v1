"""Editor uploads use live Contest grants without adding contest roles."""

from copy import deepcopy
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.database import SessionLocal
from app.orm_models import ProblemRow, StaffAccountRow
from app.services import sso_client
from app.services.editor_bridge import staff
from app.services.errors import AppError
from test_editor_bridge import client, config, context, export, headers, target


def central_identity(monkeypatch, permissions, *, email=None):
    identity = {
        "account_id": uuid4().hex,
        "email": email or f"editor-global-{uuid4().hex}@example.org",
        "display_name": "서비스 운영자",
        "is_service_master": False,
        "can_access_admin": True,
        "permissions": permissions,
    }
    monkeypatch.setattr(sso_client, "enabled", lambda: True)

    def lookup(action, body):
        assert action == "accounts/by-email" and body == {"email": identity["email"]}
        return deepcopy(identity)

    monkeypatch.setattr(sso_client, "call", lookup)
    return identity


def test_global_contest_editor_lists_and_uploads_without_persisted_assignment(context, monkeypatch):
    content = export(context)
    identity = central_identity(monkeypatch, ["contest.update"])
    email = identity["email"]
    path = "/api/editor/contests"
    response = client.get(path, headers=headers("GET", path, email))
    assert response.status_code == 200, response.text
    assert context["cid"] in {item["id"] for item in response.json()["data"]["contests"]}
    path = target(context)
    response = client.post(path, content=content, headers=headers("POST", path, email, content))
    assert response.status_code == 200, response.text
    with SessionLocal() as db:
        assert db.scalar(select(StaffAccountRow).where(StaffAccountRow.email == email)) is None
        account = staff(db, email, context["cid"])
        assert account.sso_account_id == identity["account_id"]
        assert account.service_permissions == ["contest.update"]
        assert not account.is_service_master and account.contest_scopes == {} and account.contest_roles == {}
    identity["permissions"] = ["contest.admin.view"]
    path = target(context, code="C")
    response = client.post(path, content=content, headers=headers("POST", path, email, content))
    assert response.status_code == 403


@pytest.mark.parametrize("permissions", [[], ["contest.admin.view"], ["judge.queue.view"], ["users.update"]])
def test_admin_shortcut_or_read_grants_never_authorize_editor_upload(context, monkeypatch, permissions):
    identity = central_identity(monkeypatch, permissions)
    with SessionLocal() as db:
        with pytest.raises(AppError) as denied:
            staff(db, identity["email"], context["cid"])
        assert denied.value.status_code == 403
        assert db.scalar(select(StaffAccountRow).where(StaffAccountRow.email == identity["email"])) is None


def test_editor_rechecks_global_grant_inside_import_transaction(context, monkeypatch):
    content = export(context)
    identity = central_identity(monkeypatch, ["contest.update"])
    calls = []

    def lookup(action, body):
        calls.append(action)
        return {**identity, "permissions": ["contest.update"] if len(calls) == 1 else []}

    monkeypatch.setattr(sso_client, "call", lookup)
    path = target(context)
    response = client.post(path, content=content, headers=headers("POST", path, identity["email"], content))
    assert response.status_code == 403, response.text
    assert len(calls) >= 2
    with SessionLocal() as db:
        assert db.scalar(select(ProblemRow).where(ProblemRow.contest_id == context["cid"], ProblemRow.problem_code == "B")) is None


@pytest.mark.parametrize("permissions", [None, "contest.update", [True]])
def test_editor_fails_closed_for_invalid_directory_grants(context, monkeypatch, permissions):
    identity = central_identity(monkeypatch, permissions)
    with SessionLocal() as db:
        with pytest.raises(AppError) as denied:
            staff(db, identity["email"], context["cid"])
        assert denied.value.status_code == 503


def test_editor_uses_current_grants_and_master_flag_for_existing_staff(context, monkeypatch):
    email = f"editor-stale-{uuid4().hex}@example.org"
    with SessionLocal() as db:
        db.add(StaffAccountRow(email=email, display_name="이전 표시", is_service_master=True,
                               contest_scopes="{}", contest_roles="{}"))
        db.commit()
    identity = central_identity(monkeypatch, ["contest.update"], email=email)
    with SessionLocal() as db:
        account = staff(db, email, context["cid"])
        assert account.service_permissions == ["contest.update"] and not account.is_service_master
    identity["permissions"] = []
    with SessionLocal() as db:
        with pytest.raises(AppError) as denied:
            staff(db, email, context["cid"])
        assert denied.value.status_code == 403
    identity.update(permissions=["contest.update"], suspended=True)
    with SessionLocal() as db:
        with pytest.raises(AppError) as denied:
            staff(db, email, context["cid"])
        assert denied.value.status_code == 403
