"""Authorize a small LSP connection ticket; analysis never runs in an API worker."""
from uuid import uuid4

from fastapi import APIRouter, Request, Response
from starlette.concurrency import run_in_threadpool
from zoj_lsp_auth import (SessionRequestError, issue_ticket, normalized_origin,
                          read_session_request, session_response, supports_analysis_profile)

from app.judge_catalog import ACTIVE_LANGUAGES, CATALOG_DIGEST, source_filename
from app.judge_languages import require_allowed
from app.models import ContestStatus
from app.routers.participant import _allow_problem_view, _is_ended
from app.services.authz import bearer_token, has_contest_permission
from app.services.errors import AppError, authentication_required, not_found, permission_denied
from app.services.request_sessions import request_database
from app.services.responses import ok
from app.services.store import store
from app.settings import settings

router = APIRouter(tags=["language-service"])


@request_database
def _mint(contest_id, problem_id, body, request):
    token = bearer_token(request)
    if not token:
        raise authentication_required("ZOJ에 로그인해 주세요.")
    problem = store.get_problem(problem_id)
    if not problem or problem.contest_id != contest_id:
        raise not_found()
    staff = store.get_staff_by_access_token(token, touch=False) or store.get_staff_by_general_access_token(token, touch=False)
    if staff and any(has_contest_permission(staff, contest_id, p) for p in ("contest.problem.view", "contest.problem.review")):
        # This POST grants analysis of the already viewable source editor, not a
        # contest mutation. Keep the same global view grants as the GET page.
        if store.is_contest_deleted(contest_id):
            raise not_found()
        contest = store.get_contest(contest_id)
        account_id = getattr(staff, "_sso_account_id", None) or "contest-staff:" + str(staff.staff_account_id)
    else:
        participant, contest, account_id = _allow_problem_view(request, contest_id, problem.division_id, submitting=True)
        if not account_id and not participant:
            identity = store.get_general_by_access_token(token)
            local_account_id = (identity.get("account") or {}).get("account_id") if identity else None
            if not local_account_id:
                raise authentication_required("ZOJ에 로그인해 주세요.")
            account_id = "contest-account:" + str(local_account_id)
        preview = participant and participant.get("is_preview")
        if not preview and not ((_is_ended(contest) and contest.mock_judging_enabled)
                                or (participant and contest.status == ContestStatus.RUNNING and not _is_ended(contest))):
            raise permission_denied("읽기 전용 화면에서는 코드 분석 연결을 열 수 없습니다.")
        if not account_id and participant:
            account_id = "contest-member:" + str(participant["member"].team_member_id)
        if not account_id:
            raise authentication_required("ZOJ에 로그인해 주세요.")
    if not contest.lsp_enabled:
        raise AppError(403, "language_service_contest_disabled", "이 대회에서는 코드 도우미(LSP)를 사용할 수 없습니다.")
    profile = body["profileId"]
    if profile not in ACTIVE_LANGUAGES or not supports_analysis_profile(profile):
        raise AppError(422, "language_service_profile_unsupported", "지원하지 않는 분석 언어입니다.")
    require_allowed(problem, profile, contest.allowed_languages)
    session_id = body.get("sessionId") or uuid4().hex
    origin = normalized_origin(settings.public_base_url)
    ticket = issue_ticket(issuer="contest", secret=settings.lsp_signing_key.get_secret_value(), subject=account_id,
        context=f"contest:{contest_id}:problem:{problem_id}", profile_id=profile, session_id=session_id,
        origin=origin, catalog_digest=CATALOG_DIGEST)
    return ok(request, session_response(ticket=ticket, session_id=session_id, web_socket_url=settings.lsp_ws_url,
        profile_id=profile, source_name=source_filename(profile)))


@router.post("/contests/{contest_id}/problems/{problem_id}/language-service/session")
async def session(contest_id: str, problem_id: str, request: Request, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Vary"] = "Authorization, Origin"
    if not settings.lsp_enabled:
        raise AppError(503, "language_service_disabled", "코드 분석 연결이 아직 설정되지 않았습니다.")
    if request.headers.get("origin") != normalized_origin(settings.public_base_url):
        raise AppError(403, "language_service_origin_denied", "허용되지 않은 연결 요청입니다.")
    if not bearer_token(request):
        raise authentication_required("ZOJ에 로그인해 주세요.")
    try:
        body = await read_session_request(request.stream(), request.headers.get("content-type", ""))
    except SessionRequestError as error:
        raise AppError(error.status_code, "language_service_request_invalid", "분석 연결 입력을 확인해 주세요.") from None
    return await run_in_threadpool(_mint, contest_id, problem_id, body, request)
