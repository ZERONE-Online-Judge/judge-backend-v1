import hmac
from datetime import timedelta

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, EmailStr, Field

from app.models import now_utc
from app.settings import settings
from app.services.authz import bearer_token
from app.services.contest_certification import certified_ids
from app.services.contest_credits import contest_credit_assignments, contest_staff_credits
from app.services.contest_visibility import contest_payload_for_view, participation_counts_visible, visible_private_contest_ids
from app.services import core_judge_status, sso_client
from app.services.errors import AppError, not_found
from app.services.participant_access import effective_problem_restriction
from app.services.mail_templates import absolute_url, format_korean_datetime, render_branded_email
from app.services.request_sessions import request_database
from app.services.responses import ok, page
from app.services.store import store

router = APIRouter(tags=["public"])
CONTEST_REMINDERS_PATH = "/public/contest-reminders"


def _contest_participant(contest, request: Request, *, enforce_access: bool = True) -> dict | None:
    token = bearer_token(request)
    if not token:
        return None
    participant = (
        store.get_participant_by_access_token(contest.contest_id, token, enforce_access=enforce_access)
        or store.get_participant_by_general_access_token(contest.contest_id, token, enforce_access=enforce_access)
    )
    if participant and not (participant["team"].access_blocked or participant["member"].access_blocked):
        return participant
    return None


def _contest_payload(contest, request: Request, *, enforce_access: bool = True) -> dict:
    payload = contest_payload_for_view(contest)
    if enforce_access or (contest.emergency_notice and payload["emergency_notice"] is None):
        participant = _contest_participant(contest, request, enforce_access=enforce_access)
        if participant:
            return contest_payload_for_view(contest, participant)
    return payload


class ContactInquiryCreateRequest(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    sender_name: str = Field(min_length=1, max_length=120)
    sender_email: EmailStr
    body: str = Field(min_length=1, max_length=10000)


def _service_master_emails() -> list[str]:
    emails = []
    seen = set()
    for account in store.staff_accounts.values():
        if not account.is_service_master:
            continue
        email = str(account.email).strip().lower()
        if email and email not in seen:
            seen.add(email)
            emails.append(email)
    return emails


@router.get("/public/share/{code}")
def resolve_contest_share(code: str, request: Request, response: Response):
    from app.services.contest_sharing import resolve
    response.headers["Cache-Control"] = "no-store"
    return ok(request, {"contest_id": resolve(code)})


@router.get("/public/home")
@request_database
def home(request: Request):
    contests = store.visible_public_contests()
    emergency = next((notice for notice in store.service_notices.values() if notice.emergency), None)
    return ok(
        request,
        {
            "hero": {
                "title": "ZOJ",
                "subtitle": "대회 운영, 제출, 채점 큐, 스코어보드를 한 흐름으로 관리합니다.",
            },
            "active_contest_count": len(contests),
            "emergency_notice": emergency.model_dump(mode="json") if emergency else None,
        },
    )


@router.get("/public/contest-counts")
@request_database
def contest_counts(request: Request, response: Response):
    response.headers["Cache-Control"] = "public, max-age=60"
    return ok(request, store.contest_counts())


@router.get("/public/contests")
@request_database
def contests(request: Request, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Vary"] = "Authorization"
    allowed_ids = visible_private_contest_ids(bearer_token(request))
    entries = store.visible_public_contests(allowed_ids)
    certified = certified_ids([c.contest_id for c in entries])
    return page(request, [_contest_payload(c, request, enforce_access=False) |
                          {"zoj_certified": c.contest_id in certified} for c in entries])


@router.get(CONTEST_REMINDERS_PATH)
def contest_reminders(request: Request):
    origin = request.headers.get("origin")
    if origin is not None and origin not in settings.contest_reminder_allowed_origins:
        raise AppError(403, "origin_denied", "허용되지 않은 대회 알림 요청입니다.")
    token = request.cookies.get(sso_client.COOKIE)
    identity = None
    if token and sso_client.enabled():
        try:
            identity = sso_client.inspect_cookie(token)
        except AppError as error:
            if error.status_code not in {401, 404}:
                raise
    now = now_utc()
    data = {"items": [], "viewer": None, "server_time": now.isoformat()}
    if identity is not None and identity.expires_at > now.timestamp():
        membership_email = identity.membership_email or identity.email
        data["items"] = store.participant_contest_reminders(str(membership_email), now=now)
        data["viewer"] = hmac.digest(
            settings.auth_token_secret.encode(),
            f"contest-reminders:v1:{identity.session_id}".encode(),
            "sha256",
        ).hex()
    return ok(request, data)


@router.get("/public/contests/{contest_id}")
def contest_detail(contest_id: str, request: Request, response: Response):
    data, assignments = _contest_detail_data(contest_id, request)
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Vary"] = "Authorization"
    # Identity lookup does not keep a Contest DB connection checked out.
    data["staff_credits"] = contest_staff_credits(assignments)
    return ok(request, data)


@request_database
def _contest_detail_data(contest_id: str, request: Request):
    allowed_ids = visible_private_contest_ids(bearer_token(request))
    contest = store.get_public_contest(contest_id, allow_private=contest_id in allowed_ids)
    if not contest:
        raise not_found()
    participant = _contest_participant(contest, request)
    return {
        "contest": contest_payload_for_view(contest, participant) | {"zoj_certified": bool(certified_ids([contest_id]))},
        "problem_restriction": effective_problem_restriction(contest, participant["team"], participant["member"]).value if participant else "none",
        "divisions": [division.model_dump(mode="json") for division in store.contest_divisions(contest_id)],
        **(store.contest_participation_counts(contest_id) if participation_counts_visible(contest) else {}),
    }, contest_credit_assignments(contest)


@router.get("/public/service-notices")
@request_database
def service_notices(request: Request):
    notices = [notice.model_dump(mode="json") for notice in store.service_notices.values()]
    return page(request, notices)


@router.get("/public/service-notices/{notice_id}/files/{file_id}")
def notice_file(notice_id: str, file_id: str, request: Request, download: bool = False):
    from app.orm_models import ServiceNoticeRow
    from app.services import notice_files
    from app.services.request_sessions import current_session

    with current_session() as db:
        row = db.get(ServiceNoticeRow, notice_id)
        item = next((it for it in row.attachments if it["id"] == file_id), None) if row else None
    if not item:
        raise not_found()
    return notice_files.serve(item, request.headers.get("range"), download)


@router.get("/public/service-notices/{notice_id}")
@request_database
def service_notice_detail(notice_id: str, request: Request):
    notice = store.service_notices.get(notice_id)
    if not notice:
        raise not_found()
    return ok(request, notice.model_dump(mode="json"))


@router.post("/public/contact-inquiries")
def create_contact_inquiry(payload: ContactInquiryCreateRequest, request: Request):
    inquiry = store.create_contact_inquiry(
        payload.title.strip(),
        payload.sender_name.strip(),
        str(payload.sender_email).strip(),
        payload.body.strip(),
    )
    subject = f"[ZOJ] 서비스 문의 접수: {inquiry.title}"
    received_at = f"{format_korean_datetime(inquiry.created_at)} KST"
    inquiry_url = absolute_url("/admin/inquiries")
    body_text = "\n".join(
        [
            "서비스 문의가 접수되었습니다.",
            "",
            f"문의 ID: {inquiry.contact_inquiry_id}",
            f"제목: {inquiry.title}",
            f"이름: {inquiry.sender_name}",
            f"이메일: {inquiry.sender_email}",
            f"접수 시각: {received_at}",
            "",
            "문의 본문:",
            inquiry.body,
            "",
            "서비스 관리자 페이지에서 답변을 등록하면 문의자에게 이메일이 발송됩니다.",
            f"바로가기: {inquiry_url}",
        ]
    )
    for email in _service_master_emails():
        store.enqueue_mail(
            "contact_inquiry_created",
            email,
            subject,
            body_text,
            render_branded_email(
                eyebrow="서비스 문의 접수",
                title="서비스 문의가 접수되었습니다",
                preheader=inquiry.title,
                body=[
                    "서비스 문의가 접수되었습니다.",
                    "서비스 관리자 페이지에서 답변을 등록하면 문의자에게 이메일이 발송됩니다.",
                ],
                meta=[
                    ("문의 ID", inquiry.contact_inquiry_id),
                    ("제목", inquiry.title),
                    ("이름", inquiry.sender_name),
                    ("이메일", str(inquiry.sender_email)),
                    ("접수 시각", received_at),
                ],
                sections=[("문의 본문", inquiry.body)],
                button_label="문의 확인하기",
                button_url=inquiry_url,
            ),
        )
    return ok(request, inquiry.model_dump(mode="json"))


@router.get("/public/judge-status")
@request_database
def judge_status(request: Request):
    # Submission activity is private: even aggregate workload can reveal
    # competitors' submissions during a contest.
    if settings.core_judge_enabled:
        count = core_judge_status.read_online_nodes()
        if count is None:
            raise AppError(503, "judge_status_unavailable", "채점 서버 연결 상태를 확인하지 못했습니다.")
    else:
        active_since = now_utc() - timedelta(seconds=max(5, settings.judge_node_active_window_seconds))
        count = sum(
            node.node_name != core_judge_status.RELAY_NODE_NAME
            and node.schedulable and node.allow_zoj and node.last_heartbeat_at >= active_since
            for node in store.judge_nodes.values()
        )
    return ok(request, {"active_node_count": count})


@router.get("/public/rules")
@request_database
def rules(request: Request):
    return ok(
        request,
        {
            "sections": [
                {"anchor": "login", "title": "참가자 이메일 OTP 로그인"},
                {"anchor": "submit", "title": "대회 종료 전까지 제출 가능"},
                {"anchor": "freeze", "title": "종료 1시간 전 프리즈"},
            ]
        },
    )
