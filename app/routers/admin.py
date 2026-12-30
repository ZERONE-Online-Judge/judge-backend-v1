import asyncio
from contextlib import asynccontextmanager
from starlette.datastructures import UploadFile
from starlette.concurrency import run_in_threadpool
from datetime import datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, Path, Query, Request, Response
from pydantic import BaseModel, EmailStr, Field, StrictBool, ConfigDict, field_validator, model_validator
from sqlalchemy import func, select

from app.routers.operator import ContestSettingsUpdateRequest, _contest_staff_payload
from app.models import ContestAffiliationName, ContestStatus, ContestVisibility, JudgeNode, now_utc
from app.orm_models import ContestRow, ServiceNoticeRow, StaffAccountRow
from app.presentation_alerts import AlertMinutes, default_alert_minutes
from app.settings import settings
from app.services.authz import require_service_master
from app.services.change_notices import ChangeNoticeRoute
from app.services.contest_roles import title_for_roles
from app.services.contest_certification import management_status
from app.services.errors import AppError, not_found
from app.services.mail_templates import absolute_url, format_korean_datetime, operator_assignment_mail, render_branded_email
from app.services.mail_logs import list_mail_logs, mail_log_filters, mail_log_preview
from app.services.responses import ok, page
from app.services.service_permissions import has_service_permission
from app.services.store import SERVICE_MASTER_OPERATOR_ERROR, store
from app.services import admin_editor_jobs

router = APIRouter(tags=["admin"], route_class=ChangeNoticeRoute)


@router.get("/admin/judge/editor-jobs")
async def editor_jobs(
    request: Request, response: Response,
    page: int = Query(default=1, ge=1, le=1000000),
    page_size: int = Query(default=20, ge=1, le=100),
    q: str = Query(default="", max_length=200),
    kind: admin_editor_jobs.JobKind = "all",
    category: admin_editor_jobs.JobCategory = "all",
    status: admin_editor_jobs.JobStatus = "all",
):
    account = require_service_master(request, "judge.queue.view")
    response.headers["Cache-Control"] = "no-store"
    return ok(request, await admin_editor_jobs.read(str(account.email), page=page, page_size=page_size,
        q=q, kind=kind, category=category, status=status))


@router.get("/admin/judge/editor-jobs/{job_id}")
async def editor_job(
    request: Request, response: Response,
    job_id: str = Path(pattern=r"^[a-f0-9]{32}$"),
):
    account = require_service_master(request, "judge.queue.view")
    response.headers["Cache-Control"] = "no-store"
    return ok(request, await admin_editor_jobs.read(str(account.email), job_id=job_id))


def _page_slice(items: list, limit: int, cursor: str | None) -> tuple[list, str | None]:
    safe_limit = max(1, min(limit, 300))
    start = 0
    if cursor:
        try:
            start = max(0, int(cursor))
        except ValueError:
            start = 0
    end = start + safe_limit
    next_cursor = str(end) if end < len(items) else None
    return items[start:end], next_cursor


def _node_with_activity(node: JudgeNode, jobs: dict | None = None, editor_running: int = 0) -> dict:
    active_since = now_utc() - timedelta(seconds=max(5, settings.judge_node_active_window_seconds))
    heartbeat_age = max(0, int((now_utc() - node.last_heartbeat_at).total_seconds()))
    actual_running = len(
        [
            job
            for job in (jobs or store.judge_jobs).values()
            if job.status == "running" and job.assigned_node_id == node.judge_node_id
        ]
    )
    actual_running += editor_running
    payload = node.model_dump(mode="json")
    payload["is_active"] = node.last_heartbeat_at >= active_since
    payload["heartbeat_age_seconds"] = heartbeat_age
    payload["reported_running_job_count"] = node.running_job_count
    payload["actual_running_job_count"] = actual_running
    payload["running_job_count_mismatch"] = node.running_job_count != actual_running
    return payload


def _pending_queue_ranks(jobs: dict | None = None) -> dict[str, int]:
    pending_jobs = sorted(
        (
            job
            for job in (jobs or store.judge_jobs).values()
            if job.status == "pending"
        ),
        key=lambda job: job.queue_position,
    )
    return {
        job.submission_id: index
        for index, job in enumerate(pending_jobs, start=1)
    }


def _submission_queue_position(submission_id: str, jobs: dict | None = None) -> int | None:
    return _pending_queue_ranks(jobs).get(submission_id)


def _admin_judge_submission_payload(submission, actor, *, include_source: bool = False) -> dict:
    exclude = set() if actor.is_service_master else {"judge_message", "compile_message"}
    if not has_service_permission(actor, "users.view"):
        exclude.add("submitted_by_email")
    payload = submission.model_dump(mode="json", exclude=exclude)
    if not include_source or not actor.is_service_master:
        payload["source_code"] = None
    return payload


def _admin_judge_job_payload(job, actor):
    return job.model_dump(mode="json", exclude=set() if actor.is_service_master else {"lease_token"}) if job else None


class ContestCreateRequest(BaseModel):
    certification_requested: StrictBool = False
    certification_inquiry_id: str | None = Field(default=None, pattern=r"^[a-f0-9-]{36}$")
    scoring_mode: Literal["icpc", "ioi"] = "icpc"
    freeze_submission_count_visible: bool = True
    title: str | None = None
    organization_name: str
    organizer_name: ContestAffiliationName = ""
    sponsor_name: ContestAffiliationName = ""
    overview: str | None = None
    overview_format: Literal["text"] = "text"
    visibility: ContestVisibility = ContestVisibility.PUBLIC
    visibility_after_end: ContestVisibility = ContestVisibility.PUBLIC
    status: ContestStatus = ContestStatus.DRAFT
    start_at: datetime | None = None
    end_at: datetime | None = None
    freeze_at: datetime | None = None
    presentation_freeze_alert_minutes: AlertMinutes = Field(default_factory=default_alert_minutes)
    presentation_end_alert_minutes: AlertMinutes = Field(default_factory=default_alert_minutes)
    operator_email: EmailStr | None = None
    operator_display_name: str | None = Field(default=None, min_length=1, max_length=120)

    @field_validator("operator_display_name")
    @classmethod
    def nonblank_operator_name(cls, value):
        if value is not None and not value.strip():
            raise ValueError("표시 이름을 입력해 주세요.")
        return value.strip() if value is not None else None


class ContestDivisionCreateRequest(BaseModel):
    code: str
    name: str
    description: str = ""
    display_order: int = 1


class ContestOperatorCreateRequest(BaseModel):
    email: EmailStr
    display_name: str | None = None


class ServiceNoticeCreateRequest(BaseModel):
    pinned: bool = False
    title: str
    summary: str
    body: str
    body_format: Literal["text", "markdown", "html"] = "text"
    emergency: bool = False


class ServiceNoticeUpdateRequest(BaseModel):
    pinned: bool | None = None
    pin_move: Literal["up", "down"] | None = None
    title: str | None = None
    summary: str | None = None
    body: str | None = None
    body_format: Literal["text", "markdown", "html"] | None = None
    remove_ids: list[str] = Field(default_factory=list, max_length=10)
    emergency: bool | None = None


class ContactInquiryAnswerRequest(BaseModel):
    answer_body: str


class ContestDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm_title: str = Field(min_length=1, max_length=255)


@router.get("/admin/users")
def admin_users(request: Request, q: str = Query(default="", max_length=200),
                password: Literal["all", "set", "unset"] = "all",
                sort: Literal["email", "name", "contest_count", "created_at", "password_updated_at"] = "email",
                order: Literal["asc", "desc"] = "asc",
                limit: int = Query(default=25, ge=1, le=100),
                offset: int = Query(default=0, ge=0)):
    require_service_master(request)
    from app.services.admin_users import list_users
    users, total = list_users(q, password, limit, offset, sort, order)
    return page(request, users, limit=limit, current_cursor=str(offset),
                next_cursor=str(offset + limit) if offset + limit < total else None,
                total_count=total)


@router.get("/admin/users/detail")
def admin_user_detail(request: Request, email: str = Query(min_length=1, max_length=254)):
    require_service_master(request)
    from app.services.admin_users import user_detail
    return ok(request, user_detail(email))


@router.get("/admin/dashboard")
async def dashboard(request: Request):
    require_service_master(request, "overview.view")
    jobs = store.judge_jobs
    node_payloads = [_node_with_activity(node, jobs) for node in store.judge_nodes.values()]
    return ok(
        request,
        {
            "contest_count": len(store.contests),
            "pending_jobs": len([job for job in store.judge_jobs.values() if job.status == "pending"]),
            "mail_queue_pending": len([mail for mail in store.mail_queue.values() if mail.status == "pending"]),
            "judge_node_count": len(node_payloads),
            "active_judge_node_count": len([node for node in node_payloads if node["is_active"]]),
        },
    )


@router.get("/admin/mail-usage")
def admin_mail_usage(request: Request, response: Response):
    require_service_master(request, "mail.delivery.view")
    from app.services.resend_usage import mail_usage
    response.headers["Cache-Control"] = "no-store"
    return ok(request, mail_usage())


@router.get("/admin/contests")
async def admin_contests(request: Request):
    require_service_master(request, "contest.view")
    entries = store.contests
    states = management_status(list(entries))
    return page(request, [c.model_dump(mode="json") | states.get(c.contest_id, {"zoj_certified": False})
                          for c in entries.values()])


@router.post("/admin/contests")
async def create_contest(payload: ContestCreateRequest, request: Request):
    account = require_service_master(request, "contest.create")
    operator_email = str(payload.operator_email) if payload.operator_email else None
    if operator_email and not has_service_permission(account, "contest.owner.assign"):
        raise AppError(403, "permission_denied", "대회 총괄 배정 권한이 필요합니다.")
    if operator_email and not account.is_service_master:
        from app.services import sso_client
        try:
            target = sso_client.call("accounts/by-email", {"email": operator_email})
        except AppError as error:
            if error.code != "account_not_found":
                raise
            raise AppError(422, "contest_owner_target_invalid", "등록된 ZOJ 계정을 선택해 주세요.") from error
        if target.get("is_service_master") or target.get("suspended") or target.get("suspended_at"):
            raise AppError(409, "contest_owner_target_invalid", "해당 계정은 대회 총괄로 배정할 수 없습니다.")
    if operator_email and store.is_service_master_email(operator_email):
        raise AppError(409, "service_master_operator_immutable", "서비스 마스터는 모든 대회 권한을 자동으로 가지므로 대회 운영자로 추가할 수 없습니다.")
    received = None
    if payload.certification_inquiry_id:
        if not payload.certification_requested or not has_service_permission(account, "inquiries.view"):
            raise AppError(403, "permission_denied", "인증 신청서를 연결할 권한이 없습니다.")
        from app.services import sso_client
        receipt = await run_in_threadpool(sso_client.call, "certification-application",
                                          {"inquiry_id": payload.certification_inquiry_id})
        received = datetime.fromtimestamp(receipt["created_at"], tz=now_utc().tzinfo)
    if payload.certification_requested and payload.status != ContestStatus.DRAFT:
        raise AppError(422, "certification_draft", "인증 대회는 초안으로 만든 뒤 일정을 확정해 주세요.")
    contest = store.create_contest(
        payload.title,
        payload.organization_name,
        payload.overview,
        payload.start_at,
        payload.end_at,
        payload.freeze_at,
        payload.status,
        scoring_mode=payload.scoring_mode,
        overview_format=payload.overview_format,
        organizer_name=payload.organizer_name,
        sponsor_name=payload.sponsor_name,
        freeze_submission_count_visible=payload.freeze_submission_count_visible,
        visibility=payload.visibility,
        visibility_after_end=payload.visibility_after_end,
        presentation_freeze_alert_minutes=payload.presentation_freeze_alert_minutes,
        presentation_end_alert_minutes=payload.presentation_end_alert_minutes,
        certification_actor=account if payload.certification_requested else None,
        certification_received=received,
        certification_inquiry_id=payload.certification_inquiry_id,
    )
    if operator_email:
        try:
            operator = store.upsert_contest_operator(contest.contest_id, operator_email,
                payload.operator_display_name or operator_email, protected_master=True)
        except ValueError as exc:
            message = str(exc)
            if message == SERVICE_MASTER_OPERATOR_ERROR:
                raise AppError(409, "service_master_operator_immutable", "서비스 마스터는 모든 대회 권한을 자동으로 가지므로 대회 운영자로 추가할 수 없습니다.")
            if message.startswith("operator email cannot be participant email:"):
                raise AppError(422, "validation_error", message, {"field": "operator_email_conflict"})
            raise AppError(404, "not_found", message)
        content = operator_assignment_mail(
            contest_title=contest.title,
            organization_name=contest.organization_name,
            display_name=operator.display_name,
            role_label=title_for_roles(operator.contest_roles.get(contest.contest_id, ["master"])) or "마스터",
            starts_at=None if contest.status in {ContestStatus.DRAFT, ContestStatus.SCHEDULE_TBD} else contest.start_at,
            console_url=absolute_url(f"/operator/contests/{contest.contest_id}"),
        )
        store.enqueue_mail(
            "contest_operator_assigned",
            operator_email,
            content.subject,
            content.body_text,
            content.body_html,
            contest_id=contest.contest_id,
        )
    return ok(request, contest.model_dump(mode="json"))


@router.get("/admin/contests/lookup")
async def admin_contest_lookup(request: Request):
    actor = require_service_master(request, "contest.view", "contest.owner.assign", "contest.admin.view", "contest.update", "contest.delete")
    can_assign_owner = has_service_permission(actor, "contest.owner.assign")
    contests = store.contests
    states = management_status(list(contests))
    owner_names = {}
    if can_assign_owner:
        with store._session() as db:
            owner_names = dict(db.execute(select(ContestRow.contest_id, StaffAccountRow.display_name)
                .join(StaffAccountRow, StaffAccountRow.staff_account_id == ContestRow.owner_staff_account_id)).all())
    return page(request, [
        {"contest_id": c.contest_id, "title": c.title, "status": c.status.value,
         **states.get(c.contest_id, {}),
         **({"owner_name": owner_names.get(c.contest_id)} if can_assign_owner else {})}
        for c in contests.values()
    ])


@router.get("/admin/contests/{contest_id}")
async def admin_contest_detail(contest_id: str, request: Request):
    require_service_master(request, "contest.admin.view", "contest.update")
    contest = store.get_contest(contest_id)
    if not contest or store.is_contest_deleted(contest_id):
        raise not_found()
    return ok(request, contest.model_dump(mode="json") | management_status([contest_id]).get(contest_id, {"zoj_certified": False}))


@router.patch("/admin/contests/{contest_id}")
async def admin_contest_update(contest_id: str, payload: ContestSettingsUpdateRequest, request: Request):
    require_service_master(request, "contest.update")
    from app.routers.operator import update_contest_settings
    return await update_contest_settings(contest_id, payload, request)


class ContestOwnerAssignment(BaseModel):
    account_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")


@router.put("/admin/contests/{contest_id}/owner")
async def admin_contest_owner(contest_id: str, payload: ContestOwnerAssignment, request: Request):
    actor = require_service_master(request, "contest.owner.assign")
    from app.services import sso_client
    identity = sso_client.call(f"accounts/{payload.account_id}", {})
    if identity.get("account_id") != payload.account_id:
        raise AppError(503, "sso_unavailable", "공통 계정 응답을 확인할 수 없습니다.")
    if identity.get("is_service_master"):
        raise AppError(409, "service_master_operator_immutable", "서비스 마스터는 대회 총괄로 배정할 수 없습니다.")
    if identity.get("suspended") or identity.get("suspended_at"):
        raise AppError(409, "contest_owner_target_invalid", "정지된 계정은 대회 총괄로 배정할 수 없습니다.")
    email = identity.get("membership_email") or identity["email"]
    accounts = store.transfer_contest_owner(contest_id, email, actor,
        service_authorized=True, target_name=identity.get("display_name") or identity.get("handle") or email)
    return ok(request, {"account_id": payload.account_id,
                        "operators": [_contest_staff_payload(item, contest_id) for item in accounts]})


@router.get("/admin/contests/{contest_id}/divisions")
async def admin_contest_divisions(contest_id: str, request: Request):
    require_service_master(request, "contest.view")
    if contest_id not in store.contests:
        raise not_found()
    return ok(
        request,
        [
            division.model_dump(mode="json")
            for division in store.contest_divisions(contest_id)
        ],
    )


@router.delete("/admin/contests/{contest_id}")
def remove_contest(contest_id: str, payload: ContestDeleteRequest, request: Request):
    require_service_master(request, "contest.delete")
    from app.services.contest_deletion import delete_contest
    return ok(request, delete_contest(contest_id, payload.confirm_title))


@router.post("/admin/contests/{contest_id}/divisions")
async def create_contest_division(contest_id: str, payload: ContestDivisionCreateRequest, request: Request):
    require_service_master(request, "contest.update")
    try:
        division = store.create_contest_division(contest_id, payload.code, payload.name, payload.description, payload.display_order)
    except ValueError as exc:
        raise AppError(404, "not_found", str(exc))
    return ok(request, division.model_dump(mode="json"))


@router.post("/admin/contests/{contest_id}/operators")
async def create_contest_operator(contest_id: str, payload: ContestOperatorCreateRequest, request: Request):
    require_service_master(request)
    try:
        operator = store.upsert_contest_operator(contest_id, str(payload.email), payload.display_name or str(payload.email), protected_master=True)
    except ValueError as exc:
        message = str(exc)
        if message == SERVICE_MASTER_OPERATOR_ERROR:
            raise AppError(409, "service_master_operator_immutable", "서비스 마스터는 모든 대회 권한을 자동으로 가지므로 대회 운영자로 추가할 수 없습니다.")
        if message.startswith("operator email cannot be participant email:"):
            raise AppError(422, "validation_error", message, {"field": "operator_email_conflict"})
        raise AppError(404, "not_found", message)
    contest = store.contests.get(contest_id)
    if contest:
        content = operator_assignment_mail(
            contest_title=contest.title,
            organization_name=contest.organization_name,
            display_name=operator.display_name,
            role_label=title_for_roles(operator.contest_roles.get(contest_id, ["master"])) or "마스터",
            starts_at=None if contest.status in {ContestStatus.DRAFT, ContestStatus.SCHEDULE_TBD} else contest.start_at,
            console_url=absolute_url(f"/operator/contests/{contest_id}"),
        )
        store.enqueue_mail(
            "contest_operator_assigned",
            str(payload.email),
            content.subject,
            content.body_text,
            content.body_html,
            contest_id=contest_id,
        )
    return ok(request, operator.model_dump(mode="json"))


@router.get("/admin/service-managers")
async def service_managers(request: Request):
    require_service_master(request)
    return page(request, [staff.model_dump(mode="json") for staff in store.staff_accounts.values()])


@router.get("/admin/service-notices")
async def admin_service_notices(request: Request):
    require_service_master(request, "notices.view")
    notices = [notice.model_dump(mode="json") for notice in store.service_notices.values()]
    return page(request, notices)


@router.get("/admin/service-notices/lookup")
def admin_service_notice_lookup(request: Request, q: str = Query(default="", max_length=200),
                                limit: int = Query(default=20, ge=1, le=50)):
    require_service_master(request, "notices.update", "notices.delete")
    query = select(ServiceNoticeRow.service_notice_id, ServiceNoticeRow.title, ServiceNoticeRow.published_at)
    if term := q.strip().lower():
        query = query.where(
            func.lower(ServiceNoticeRow.title).contains(term, autoescape=True)
            | (ServiceNoticeRow.service_notice_id == term)
        )
    with store._session() as db:
        rows = db.execute(query.order_by(ServiceNoticeRow.pin_order.asc().nulls_last(), ServiceNoticeRow.published_at.desc(),
            ServiceNoticeRow.service_notice_id).limit(limit)).mappings().all()
        return page(request, [dict(row) for row in rows], limit=limit)


@asynccontextmanager
async def notice_data(request, model):
    form = None
    try:
        if request.headers.get("content-type", "").startswith("multipart/form-data"):
            form = await request.form(max_files=10, max_fields=1)
            files = form.getlist("files")
            if not all(isinstance(item, UploadFile) for item in files):
                raise AppError(422, "notice_file", "첨부 파일을 확인해 주세요.")
            body = form.get("notice")
        else:
            files, body = [], await request.body()
        try:
            payload = model.model_validate_json(body)
        except (ValueError, TypeError):
            raise AppError(422, "validation_error", "공지 형식과 내용을 확인해 주세요.") from None
        yield payload, files
    finally:
        if form is not None:
            await form.close()


@router.post("/admin/service-notices")
async def create_service_notice(request: Request):
    actor = require_service_master(request, "notices.create")
    async with notice_data(request, ServiceNoticeCreateRequest) as (payload, files):
        notice = await run_in_threadpool(store.create_service_notice, files=files, author_handle=actor._sso_handle,
                                         **payload.model_dump())
    return ok(request, notice.model_dump(mode="json"))


@router.patch("/admin/service-notices/{notice_id}")
async def update_service_notice(notice_id: str, request: Request):
    actor = require_service_master(request, "notices.update")
    async with notice_data(request, ServiceNoticeUpdateRequest) as (payload, files):
        notice = await run_in_threadpool(store.update_service_notice, notice_id, files=files,
                                         **payload.model_dump(exclude_unset=True))
    if not notice:
        raise AppError(404, "not_found", "Service notice was not found.")
    exclude = set() if has_service_permission(actor, "notices.view") else {"summary", "body", "body_format", "attachments"}
    return ok(request, notice.model_dump(mode="json", exclude=exclude))


@router.delete("/admin/service-notices/{notice_id}")
async def delete_service_notice(notice_id: str, request: Request):
    require_service_master(request, "notices.delete")
    deleted = store.delete_service_notice(notice_id)
    if not deleted:
        raise AppError(404, "not_found", "Service notice was not found.")
    return ok(request, {"service_notice_id": notice_id, "deleted": True})


@router.get("/admin/contact-inquiries")
async def admin_contact_inquiries(request: Request, certification_inquiry_id: str | None = None):
    actor = require_service_master(request, "inquiries.view")
    if certification_inquiry_id:
        from app.orm_models import ContestCertificationRow
        from app.services.request_sessions import current_session

        if not has_service_permission(actor, "contest.create"):
            raise AppError(403, "permission_denied", "대회 생성 권한이 필요합니다.")
        with current_session() as db:
            linked = db.scalar(select(ContestCertificationRow.contest_id).where(
                ContestCertificationRow.inquiry_id == certification_inquiry_id))
        return ok(request, {"contest_id": linked})
    inquiries = [item.model_dump(mode="json") for item in store.contact_inquiries.values()]
    inquiries.sort(key=lambda item: item.get("created_at", ""), reverse=True)
    return page(request, inquiries)


@router.get("/admin/audit-logs")
def admin_audit_logs(
    request: Request,
    scope: str | None = None,
    contest_id: str | None = None,
    actor_email: str | None = None,
    limit: int = 100,
    cursor: str | None = None,
):
    require_service_master(request, "audit_log.view")
    safe_scope = scope if scope in {"admin", "operator"} else None
    logs, next_cursor, total_count = store.list_operational_audit_logs(
        scope=safe_scope,
        contest_id=contest_id or None,
        actor_email=actor_email or None,
        limit=limit,
        cursor=cursor,
    )
    return page(
        request,
        [item.model_dump(mode="json") for item in logs],
        next_cursor=next_cursor,
        limit=max(1, min(limit, 300)),
        total_count=total_count,
        current_cursor=cursor,
    )


@router.get("/admin/access-logs")
def admin_access_logs(
    request: Request,
    account_scope: str | None = None,
    contest_id: str | None = None,
    email: str | None = None,
    limit: int = 100,
    cursor: str | None = None,
):
    require_service_master(request, "access_log.view")
    safe_scope = account_scope if account_scope in {"general", "participant"} else None
    logs, next_cursor, total_count = store.list_access_logs(
        account_scope=safe_scope,
        contest_id=contest_id or None,
        email=email or None,
        limit=limit,
        cursor=cursor,
    )
    return page(
        request,
        [item.model_dump(mode="json") for item in logs],
        next_cursor=next_cursor,
        limit=max(1, min(limit, 300)),
        total_count=total_count,
        current_cursor=cursor,
    )


@router.get("/admin/access-log-stats")
def admin_access_log_stats(request: Request, contest_id: str | None = None):
    require_service_master(request, "access_log.view")
    return ok(request, store.access_log_stats(contest_id=contest_id or None))


@router.post("/admin/contact-inquiries/{inquiry_id}/complete")
def complete_contact_inquiry(inquiry_id: str, request: Request):
    actor = require_service_master(request, "inquiries.update")
    inquiry = store.complete_contact_inquiry(inquiry_id, str(actor.email))
    if not inquiry:
        raise not_found()
    return ok(request, inquiry.model_dump(mode="json", include={"contact_inquiry_id", "status", "answered_at"}))


@router.post("/admin/contact-inquiries/{inquiry_id}/answer")
async def answer_contact_inquiry(inquiry_id: str, payload: ContactInquiryAnswerRequest, request: Request):
    account = require_service_master(request, "inquiries.update")
    answer_body = payload.answer_body.strip()
    if not answer_body:
        raise AppError(422, "validation_error", "Answer body is required.")
    inquiry = store.answer_contact_inquiry(inquiry_id, answer_body, str(account.email))
    if not inquiry:
        raise not_found()
    store.enqueue_mail(
        "contact_inquiry_answered",
        str(inquiry.sender_email),
        f"[ZOJ] 문의 답변: {inquiry.title}",
        "\n".join(
            [
                f"{inquiry.sender_name}님, 안녕하세요.",
                "문의하신 내용에 대한 답변을 전달드립니다.",
                "",
                f"문의 제목: {inquiry.title}",
                "",
                "새 답변:",
                answer_body,
                "",
                "문의 내용:",
                inquiry.body,
            ]
        ),
        render_branded_email(
            title=f"문의 답변: {inquiry.title}",
            eyebrow="서비스 문의 답변",
            preheader="문의하신 내용에 대한 답변을 전달드립니다.",
            body=[
                f"{inquiry.sender_name}님, 안녕하세요.",
                "문의하신 내용에 대한 답변을 전달드립니다.",
            ],
            meta=[
                ("문의 제목", inquiry.title),
                ("답변자", str(account.email)),
                ("답변 시각", f"{format_korean_datetime(inquiry.answered_at)} KST" if inquiry.answered_at else "-"),
            ],
            sections=[
                ("새 답변", answer_body),
                ("문의 본문", inquiry.body),
            ],
        ),
    )
    visible = None if has_service_permission(account, "inquiries.view") else {
        "contact_inquiry_id", "title", "status", "answered_at",
    }
    return ok(request, inquiry.model_dump(mode="json", include=visible))


@router.get("/admin/judge/dashboard")
async def judge_dashboard(
    request: Request,
    include_queue: bool = False,
    status_filter: str = "pending,running",
    limit: int = 50,
    cursor: str | None = None,
):
    actor = require_service_master(request, "judge.server.view")
    can_read_queue = has_service_permission(actor, "judge.queue.view")
    jobs = list(store.judge_jobs.values())
    jobs_by_id = {job.judge_job_id: job for job in jobs}
    from app.services import editor_execution
    editor_stats = await asyncio.to_thread(editor_execution.stats, store._session)
    node_payloads = [_node_with_activity(node, jobs_by_id, editor_stats["running_by_node"].get(node.judge_node_id, 0)) for node in store.judge_nodes.values()]
    queue_payload: list[dict] = []
    queue_page = {"limit": max(1, min(limit, 300)), "next_cursor": None}
    if include_queue and can_read_queue:
        allowed = {token.strip() for token in status_filter.split(",") if token.strip()}
        if not allowed:
            allowed = {"pending", "running"}
        filtered = [job for job in jobs if job.status in allowed]
        filtered.sort(key=lambda item: item.created_at, reverse=True)
        queue_slice, next_cursor = _page_slice(filtered, limit, cursor)
        queue_payload = [_admin_judge_job_payload(job, actor) for job in queue_slice]
        queue_page["next_cursor"] = next_cursor
    return ok(
        request,
        {
            "nodes": node_payloads,
            "queue": queue_payload,
            "queue_page": queue_page,
            "queue_stats": {
                "pending_count": len([job for job in jobs if job.status == "pending"]) + editor_stats["pending_count"],
                "editor_pending_count": editor_stats["pending_count"],
                "running_count": len([job for job in jobs if job.status == "running"]) + editor_stats["running_count"],
                "editor_running_count": editor_stats["running_count"],
                "succeeded_count": len([job for job in jobs if job.status == "succeeded"]),
            } if can_read_queue else {},
        },
    )


@router.get("/admin/judge/nodes/{node_id}/logs")
async def judge_node_logs(
    node_id: str,
    request: Request,
    limit: int = 200,
    cursor: str | None = None,
):
    require_service_master(request, "judge.server.view")
    result = store.list_judge_agent_logs(node_id, limit=limit, cursor=cursor)
    if result is None:
        raise not_found()
    logs, next_cursor, total_count = result
    return page(
        request,
        [item.model_dump(mode="json") for item in logs],
        next_cursor=next_cursor,
        limit=max(1, min(limit, 500)),
        total_count=total_count,
        current_cursor=cursor,
    )


@router.get("/admin/judge/submissions")
async def judge_submissions(
    request: Request,
    limit: int = 100,
    cursor: str | None = None,
    include_source: bool = False,
    contest_id: str | None = None,
    division_id: str | None = None,
):
    actor = require_service_master(request, "judge.queue.view")
    include_source = include_source and actor.is_service_master
    latest, next_cursor, total_count = store.list_submissions(
        contest_id=contest_id,
        division_id=division_id,
        include_source=include_source,
        limit=limit,
        cursor=cursor,
    )
    submission_ids = [submission.submission_id for submission in latest]
    job_by_submission_id = store.judge_jobs_by_submission_ids(submission_ids)
    contests = store.contests_by_ids([submission.contest_id for submission in latest])
    problems = store.problems_by_ids([submission.problem_id for submission in latest])
    divisions = store.divisions_by_ids([submission.division_id for submission in latest])
    teams = store.teams_by_ids([submission.participant_team_id for submission in latest])
    nodes = store.judge_nodes_by_ids(
        [
            job.assigned_node_id
            for job in job_by_submission_id.values()
            if job.assigned_node_id
        ]
    )
    queue_rank_by_submission_id = store.pending_queue_ranks(contest_id=contest_id)
    source_lengths = store.submission_source_lengths(submission_ids)
    testcase_counts = store.active_testcase_counts_by_problem_ids(
        list({submission.problem_id for submission in latest})
    )
    data = []
    for submission in latest:
        problem = problems.get(submission.problem_id)
        contest = contests.get(submission.contest_id)
        division = divisions.get(submission.division_id)
        team = teams.get(submission.participant_team_id)
        member = next((item for item in (team.members if team else []) if item.team_member_id == submission.team_member_id), None)
        job = job_by_submission_id.get(submission.submission_id)
        node = nodes.get(job.assigned_node_id) if job and job.assigned_node_id else None
        case_count = testcase_counts.get(submission.problem_id, 0)
        submission_payload = _admin_judge_submission_payload(submission, actor, include_source=include_source)
        submission_payload["queue_position"] = queue_rank_by_submission_id.get(submission.submission_id)
        submission_payload["source_code_length"] = source_lengths.get(submission.submission_id, 0)
        data.append(
            {
                "submission": submission_payload,
                "contest": {"contest_id": contest.contest_id, "title": contest.title} if contest else None,
                "division": {"division_id": division.division_id, "name": division.name} if division else None,
                "problem": {
                    "problem_id": problem.problem_id,
                    "problem_code": problem.problem_code,
                    "title": problem.title,
                    "time_limit_ms": problem.time_limit_ms,
                    "memory_limit_mb": problem.memory_limit_mb,
                } if problem else None,
                "team": {"participant_team_id": team.participant_team_id, "team_name": team.team_name} if team else None,
                "member": {"team_member_id": member.team_member_id, "name": member.name,
                           "email": member.email if has_service_permission(actor, "users.view") else None} if member else None,
                "judge_job": _admin_judge_job_payload(job, actor),
                "judge_node": node.model_dump(mode="json") if node else None,
                "active_testcase_count": case_count,
                "queue_position": queue_rank_by_submission_id.get(submission.submission_id),
            }
        )
    return page(
        request,
        data,
        next_cursor=next_cursor,
        limit=max(1, min(limit, 300)),
        total_count=total_count,
        current_cursor=cursor,
    )


@router.get("/admin/judge/submissions/{submission_id}")
async def judge_submission_detail(submission_id: str, request: Request):
    actor = require_service_master(request, "judge.queue.view")
    submission = store.get_submission(submission_id)
    if not submission:
        raise not_found()
    contests = store.contests_by_ids([submission.contest_id])
    problems = store.problems_by_ids([submission.problem_id])
    divisions = store.divisions_by_ids([submission.division_id])
    teams = store.teams_by_ids([submission.participant_team_id])
    jobs = store.judge_jobs
    nodes = store.judge_nodes
    testcase_sets = store.testcase_sets
    testcases = store.testcases

    testcase_by_set: dict[str, list] = {}
    for testcase in testcases.values():
        testcase_by_set.setdefault(testcase.testcase_set_id, []).append(testcase)

    problem = problems.get(submission.problem_id)
    contest = contests.get(submission.contest_id)
    division = divisions.get(submission.division_id)
    team = teams.get(submission.participant_team_id)
    member = next((item for item in (team.members if team else []) if item.team_member_id == submission.team_member_id), None)
    job = next((item for item in jobs.values() if item.submission_id == submission.submission_id), None)
    node = nodes.get(job.assigned_node_id) if job and job.assigned_node_id else None
    active_set = next((item for item in testcase_sets.values() if item.problem_id == submission.problem_id and item.is_active), None)
    case_count = len(testcase_by_set.get(active_set.testcase_set_id, [])) if active_set else 0
    queue_position = _submission_queue_position(submission.submission_id, jobs)
    return ok(
        request,
        {
            "submission": {
                **_admin_judge_submission_payload(submission, actor, include_source=True),
                "queue_position": queue_position,
                "source_code_length": len((submission.source_code or "").encode("utf-8")),
            },
            "contest": {"contest_id": contest.contest_id, "title": contest.title} if contest else None,
            "division": {"division_id": division.division_id, "name": division.name} if division else None,
            "problem": {
                "problem_id": problem.problem_id,
                "problem_code": problem.problem_code,
                "title": problem.title,
                "time_limit_ms": problem.time_limit_ms,
                "memory_limit_mb": problem.memory_limit_mb,
            } if problem else None,
            "team": {"participant_team_id": team.participant_team_id, "team_name": team.team_name} if team else None,
            "member": {"team_member_id": member.team_member_id, "name": member.name,
                       "email": member.email if has_service_permission(actor, "users.view") else None} if member else None,
            "judge_job": _admin_judge_job_payload(job, actor),
            "judge_node": node.model_dump(mode="json") if node else None,
            "active_testcase_count": case_count,
            "queue_position": queue_position,
        },
    )


@router.get("/admin/judge/submissions/{submission_id}/status:wait")
async def judge_submission_status_wait(
    submission_id: str,
    request: Request,
    wait_seconds: float = 2.0,
    poll_interval_seconds: float = 0.25,
):
    actor = require_service_master(request, "judge.queue.view")
    submission = store.get_submission(submission_id, include_source=False)
    if not submission:
        raise not_found()
    wait_budget = max(0.0, min(wait_seconds, 10.0))
    poll = max(0.1, min(poll_interval_seconds, 1.0))
    loops = max(1, int(wait_budget / poll))
    for _ in range(loops):
        updated = store.get_submission(submission_id, include_source=False)
        if not updated:
            raise not_found()
        if updated.status not in {"waiting", "preparing", "judging"}:
            payload = _admin_judge_submission_payload(updated, actor)
            payload["queue_position"] = _submission_queue_position(submission_id)
            return ok(request, payload)
        await asyncio.sleep(poll)
    latest = store.get_submission(submission_id, include_source=False)
    if not latest:
        raise not_found()
    payload = _admin_judge_submission_payload(latest, actor)
    payload["queue_position"] = _submission_queue_position(submission_id)
    return ok(request, payload)


@router.get("/admin/mail-queue")
async def mail_queue(request: Request):
    actor = require_service_master(request, "mail.delivery.view")
    exclude = set() if actor.is_service_master else {"body_text", "body_html", "subject", "recipient_email"}
    return page(request, [mail.model_dump(mode="json", exclude=exclude) for mail in store.mail_queue.values()])


@router.get("/admin/mail-logs/{mail_id}/preview")
def admin_mail_preview(mail_id: str, request: Request):
    require_service_master(request, "mail.logs.view")
    return ok(request, mail_log_preview(mail_id))


@router.get("/admin/mail-logs")
async def admin_mail_logs(request: Request, filters: dict = Depends(mail_log_filters), contest_id: str | None = None):
    require_service_master(request, "mail.logs.view")
    logs, next_cursor, total = list_mail_logs(contest_id=contest_id or None, **filters)
    return page(request, logs, next_cursor=next_cursor, limit=filters["limit"], total_count=total, current_cursor=filters["cursor"])


class NodeWorkloadsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    allow_zoj: StrictBool
    allow_editor: StrictBool

    @model_validator(mode="after")
    def one_workload(self):
        if not self.allow_zoj and not self.allow_editor:
            raise ValueError("ZOJ 또는 Editor 중 하나 이상 선택하세요.")
        return self


@router.patch("/admin/judge/nodes/{node_id}/workloads")
async def update_node_workloads(node_id: str, payload: NodeWorkloadsRequest, request: Request):
    require_service_master(request, "judge.server.update")
    from sqlalchemy import select
    from app.orm_models import JudgeNodeRow
    def save():
        with store._session() as db:
            node = db.scalar(select(JudgeNodeRow).where(JudgeNodeRow.judge_node_id == node_id).with_for_update())
            if not node:
                raise not_found()
            node.allow_zoj, node.allow_editor = payload.allow_zoj, payload.allow_editor
            db.commit()
            return {"judge_node_id": node_id, **payload.model_dump()}
    return ok(request, await asyncio.to_thread(save))
