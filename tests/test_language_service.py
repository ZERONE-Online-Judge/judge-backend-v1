from datetime import timedelta
from uuid import uuid4

import pytest
from pydantic import SecretStr, ValidationError
from zoj_lsp_auth import ANALYSIS_PROFILE_IDS, verify_ticket

from app.judge_catalog import ACTIVE_LANGUAGES, CATALOG_DIGEST
from app.models import ContestResourceAccess, ContestStatus, now_utc
from app.services.store import store
from app.settings import Settings, settings
from test_participant_access import client, context, set_access
from test_contest_sso import browser as sso_browser, restore, authorize

KEY = "contest-lsp-signing-key-" + "x" * 32
ORIGIN = "https://contest.zoj.kr"


@pytest.fixture(autouse=True)
def lsp_config(monkeypatch):
    monkeypatch.setattr(settings, "allow_empty_otp", True)
    monkeypatch.setattr(settings, "lsp_enabled", True)
    monkeypatch.setattr(settings, "lsp_signing_key", SecretStr(KEY))
    monkeypatch.setattr(settings, "lsp_ws_url", "wss://lsp.zoj.kr/lsp/ws")
    monkeypatch.setattr(settings, "public_base_url", ORIGIN)


def path(c):
    return c["base"] + f'/problems/{c["problem"].problem_id}/language-service/session'


def mint(c, *, auth="legacy", profile="cpp17", session_id=None, **kwargs):
    body = {"profileId": profile}
    if session_id is not None:
        body["sessionId"] = session_id
    return client.post(path(c), headers={**c[auth], "Origin": ORIGIN}, json=body, **kwargs)


def test_participant_and_operator_tickets_preserve_context_and_renew_authorization(context):
    c = context
    for role in ("legacy", "general", "owner", "viewer"):
        first = mint(c, auth=role)
        assert first.status_code == 200, first.text
        value = first.json()["data"]
        claims = verify_ticket(value["ticket"], {"contest": KEY}, origin=ORIGIN, expected_catalog_digest=CATALOG_DIGEST)
        assert claims.context == f'contest:{c["cid"]}:problem:{c["problem"].problem_id}'
        assert claims.sub and "@" not in claims.sub
        assert value["documentUri"] == claims.document_uri("Main.cc")
        assert "no-store" in first.headers["cache-control"]
        renewed = mint(c, auth=role, session_id=value["sessionId"])
        again = verify_ticket(renewed.json()["data"]["ticket"], {"contest": KEY}, origin=ORIGIN)
        assert claims.principal == again.principal and claims.jti != again.jti
    value = mint(c).json()["data"]
    set_access(c, True)
    assert mint(c, session_id=value["sessionId"]).status_code == 403


def test_ticket_requires_auth_scope_and_final_language_intersection(context):
    c = context
    assert client.post(path(c), headers={"Origin": ORIGIN}, json={"profileId": "cpp17"}).status_code == 401
    assert client.post(path(c), headers={"Origin": ORIGIN, "Authorization": "Bearer invalid"}, json={"profileId": "cpp17"}).status_code in (401, 404)
    assert client.post(path(c), headers={**c["legacy"], "Origin": "https://evil.example"}, json={"profileId": "cpp17"}).status_code == 403
    assert client.post(path(c).replace(c["problem"].problem_id, str(uuid4())), headers={**c["legacy"], "Origin": ORIGIN}, json={"profileId": "cpp17"}).status_code == 404
    assert mint(c, profile="legacy.cpp17").status_code == 422
    store.update_contest_settings(c["cid"], allowed_languages=["cpp17"])
    assert mint(c, profile="python311").status_code == 422
    store.update_contest_settings(c["cid"], allowed_languages=["cpp17", "python311"])
    store.update_problem(c["cid"], c["problem"].problem_id, allowed_languages=["python311"])
    assert mint(c).status_code == 422


def test_disabled_body_bounds_readonly_and_private_context(context, monkeypatch):
    c = context
    monkeypatch.setattr(settings, "lsp_enabled", False)
    assert mint(c).status_code == 503
    monkeypatch.setattr(settings, "lsp_enabled", True)
    for body in ({"profileId": "cpp17", "sessionId": "../../secret"}, {"profileId": "cpp17", "source": "secret"}, {"profileId": True}):
        assert client.post(path(c), headers={**c["legacy"], "Origin": ORIGIN}, json=body).status_code == 422
    headers = {**c["legacy"], "Origin": ORIGIN}
    assert client.post(path(c), headers=headers | {"Content-Type": "application/json"}, content='{"source":"' + 'x' * 4096 + '"}').status_code == 413
    assert client.post(path(c), headers=headers, content="x").status_code == 415
    store.update_contest_settings(c["cid"], status=ContestStatus.ENDED, end_at=now_utc() - timedelta(minutes=1), mock_judging_enabled=False)
    assert mint(c).status_code == 403
    store.update_contest_settings(c["cid"], problem_access_after_end=ContestResourceAccess.PRIVATE, mock_judging_enabled=True)
    assert mint(c).status_code == 404


def test_enabled_settings_do_not_allow_key_reuse_or_nonfixed_urls():
    good = dict(lsp_enabled=True, lsp_signing_key=KEY, lsp_ws_url="wss://lsp.zoj.kr/lsp/ws")
    assert Settings(**good).lsp_enabled
    for changes in [dict(lsp_signing_key="short"), dict(lsp_signing_key=settings.auth_token_secret),
                    dict(lsp_ws_url="wss://lsp.zoj.kr/lsp/ws?token=secret")]:
        with pytest.raises(ValidationError):
            Settings(**(good | changes))


def test_sso_operator_read_grant_and_account_suspension_apply_to_renewal(sso_browser):
    browser, identity, state = sso_browser
    identity["permissions"] = ["contest.admin.view"]
    session = restore(browser)
    contest = store.create_contest("LSP private view", "ZOJ", "", None, None, None, ContestStatus.DRAFT)
    division = store.create_contest_division(contest.contest_id, "A", "A")
    problem = store.create_problem(contest.contest_id, division.division_id, "A", "Problem", "", 1000, 128, {}, 1)
    target = f'/api/contests/{contest.contest_id}/problems/{problem.problem_id}/language-service/session'
    response = browser.post(target, headers=authorize(session["access_token"]), json={"profileId": "cpp17"})
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    claims = verify_ticket(data["ticket"], {"contest": KEY}, origin="http://testserver")
    assert claims.sub == identity["account_id"]
    state["suspended"] = True
    revoked = browser.post(target, headers=authorize(session["access_token"]),
        json={"profileId": "cpp17", "sessionId": data["sessionId"]})
    assert revoked.status_code == 401, revoked.text
    assert "ticket" not in revoked.json().get("data", {})


def test_global_editor_uses_live_grants_for_all_first_stage_profiles_and_renewal(sso_browser):
    browser, identity, _ = sso_browser
    identity["permissions"] = ["contest.update"]
    session = restore(browser)
    contest = store.create_contest("LSP global operation", "ZOJ", "", None, None, None, ContestStatus.DRAFT)
    division = store.create_contest_division(contest.contest_id, "A", "A")
    problem = store.create_problem(contest.contest_id, division.division_id, "A", "Problem", "", 1000, 128, {}, 1)
    target = f'/api/contests/{contest.contest_id}/problems/{problem.problem_id}/language-service/session'
    auth = authorize(session["access_token"])
    assert set(ANALYSIS_PROFILE_IDS) == set(ACTIVE_LANGUAGES)
    for profile in ANALYSIS_PROFILE_IDS:
        response = browser.post(target, headers=auth, json={"profileId": profile})
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        claims = verify_ticket(data["ticket"], {"contest": KEY}, origin="http://testserver")
        assert claims.sub == identity["account_id"] and claims.profile_id == profile
    for unsupported in set(ACTIVE_LANGUAGES) - set(ANALYSIS_PROFILE_IDS):
        response = browser.post(target, headers=auth, json={"profileId": unsupported})
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "language_service_profile_unsupported"
    identity["permissions"] = []
    revoked = browser.post(target, headers=auth, json={"profileId": profile, "sessionId": data["sessionId"]})
    assert revoked.status_code in (403, 404), revoked.text
    assert "ticket" not in revoked.json().get("data", {})


def test_global_preview_lsp_renews_only_while_current_operation_grant_exists(sso_browser):
    browser, identity, _ = sso_browser
    identity["permissions"] = ["contest.update"]
    session = restore(browser)
    contest = store.create_contest("LSP global preview", "ZOJ", "", None, None, None, ContestStatus.DRAFT)
    division = store.create_contest_division(contest.contest_id, "A", "A")
    problem = store.create_problem(contest.contest_id, division.division_id, "A", "Problem", "", 1000, 128, {}, 1)
    auth = authorize(session["access_token"])
    preview = browser.post(f'/api/auth/general/contests/{contest.contest_id}/participant-preview-session',
                           headers=auth, json={"division_id": division.division_id})
    assert preview.status_code == 200, preview.text
    target = f'/api/contests/{contest.contest_id}/problems/{problem.problem_id}/language-service/session'
    response = browser.post(target, headers=auth, json={"profileId": "cpp17"})
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    identity["permissions"] = []
    revoked = browser.post(target, headers=auth, json={"profileId": "cpp17", "sessionId": data["sessionId"]})
    assert revoked.status_code in (403, 404), revoked.text
    assert "ticket" not in revoked.json().get("data", {})


@pytest.mark.parametrize("role", ["legacy", "general", "owner", "viewer"])
def test_contest_lsp_switch_blocks_new_sessions_and_renewal(context, role):
    c = context
    ticket = mint(c, auth=role).json()["data"]
    store.update_contest_settings(c["cid"], lsp_enabled=False)
    for sid in (None, ticket["sessionId"]):
        denied = mint(c, auth=role, session_id=sid)
        assert denied.status_code == 403, denied.text
        assert denied.json()["error"]["code"] == "language_service_contest_disabled"
    # Other assistance switches never disable LSP implicitly.
    store.update_contest_settings(c["cid"], lsp_enabled=True, basic_io_template_enabled=False, fast_io_template_enabled=False)
    assert mint(c, auth=role).status_code == 200


def test_editor_tools_settings_are_independent_persisted_and_permission_checked(context):
    from itertools import product
    c = context
    url = f'/api/operator/contests/{c["cid"]}/settings'
    fields = ("lsp_enabled", "basic_io_template_enabled", "fast_io_template_enabled")
    contest = store.get_contest(c["cid"])
    assert all(getattr(contest, field) is True for field in fields)
    for values in product((False, True), repeat=3):
        patch = dict(zip(fields, values))
        response = client.patch(url, headers=c["owner"], json=patch)
        assert response.status_code == 200, response.text
        assert {field: response.json()["data"][field] for field in fields} == patch
        restored = store.get_contest(c["cid"])
        assert {field: getattr(restored, field) for field in fields} == patch
    # Partial updates preserve other choices, even after a fresh DB read.
    client.patch(url, headers=c["owner"], json={"lsp_enabled": False})
    current = store.get_contest(c["cid"])
    assert current.lsp_enabled is False and current.basic_io_template_enabled and current.fast_io_template_enabled
    denied = client.patch(url, headers=c["viewer"], json={"lsp_enabled": True})
    assert denied.status_code == 403
    assert store.get_contest(c["cid"]).lsp_enabled is False
    assert client.patch(url, headers=c["owner"], json={"lsp_enabled": "false"}).status_code == 422
