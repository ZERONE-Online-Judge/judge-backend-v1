"""Read-only Contest metrics for the authenticated Core admin bridge."""

import hmac
from datetime import timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, EmailStr, Field, model_validator
from sqlalchemy import func, select

from app.database import SessionLocal
from app.routers import judge_inspection
from app.models import now_utc
from app.orm_models import (
    ContestRow, JudgeJobRow, JudgeNodeRow, ParticipantTeamRow, ProblemRow,
    RejudgingRow, SubmissionRow, TeamMemberRow,
)
from app.settings import settings
from app.services.core_judge_actors import resolve_judge_actors
from app.services.core_user_context import contest_context, user_summaries


bearer = HTTPBearer(auto_error=False)


def require_core_admin(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
):
    secret = settings.core_admin_token.get_secret_value() if settings.core_admin_token else ""
    if len(secret) < 32:
        raise HTTPException(503, "Core admin bridge is not configured")
    if credentials is None or not hmac.compare_digest(credentials.credentials.encode(), secret.encode()):
        raise HTTPException(401, "Core admin credentials are required")


router = APIRouter(
    prefix="/internal/core-admin", include_in_schema=False,
    dependencies=[Depends(require_core_admin)],
)


router.include_router(judge_inspection.router)


class UserContextRequest(BaseModel):
    emails: list[EmailStr] = Field(min_length=1, max_length=50)
    detail: bool = False


JudgeActorId = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")]


class JudgeActorsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_job_ids: list[JudgeActorId] = Field(max_length=40)
    core_job_ids: list[JudgeActorId] = Field(max_length=40)

    @model_validator(mode="after")
    def limit_lookups(self):
        if len(self.source_job_ids) + len(self.core_job_ids) > 40:
            raise ValueError("At most 40 judge job identifiers are supported")
        return self


@router.post("/judge-actors")
def judge_actors(payload: JudgeActorsRequest, response: Response):
    with SessionLocal() as db:
        actors = resolve_judge_actors(db, payload.source_job_ids, payload.core_job_ids)
    response.headers["Cache-Control"] = "private, no-store"
    return {"data": actors}


@router.post("/user-context")
def user_context(payload: UserContextRequest, response: Response):
    emails = list(dict.fromkeys(email.lower() for email in payload.emails))
    if payload.detail and len(emails) != 1:
        raise HTTPException(422, "A single account is required for details")
    users = user_summaries(emails)
    if payload.detail:
        email = emails[0]
        users[email].update(contest_context(email))
    response.headers["Cache-Control"] = "private, no-store"
    return {"data": users}


def grouped(db, column, *conditions):
    return dict(db.execute(
        select(column, func.count()).where(*conditions).group_by(column).order_by(column)
    ).tuples().all())


def activity(db, timestamp, start, days, *conditions):
    # SQLite stores UTC timestamps without an offset. PostgreSQL TIMESTAMPTZ
    # must be converted to UTC explicitly before extracting the calendar day.
    date_source = func.timezone("UTC", timestamp) if db.get_bind().dialect.name == "postgresql" else timestamp
    day = func.date(date_source)
    counts = {str(key): value for key, value in db.execute(
        select(day, func.count()).where(timestamp >= start, timestamp < start + timedelta(days=days), *conditions)
        .group_by(day)
    ).tuples()}
    dates = ((start.date() + timedelta(days=offset)).isoformat() for offset in range(days))
    return [{"date": date, "count": counts.get(date, 0)} for date in dates]


def utc_timestamp(value):
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


@router.get("/overview")
def overview(response: Response, days: Annotated[int, Query(ge=1, le=31)] = 14):
    now = now_utc()
    start = (now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    active_contest = ContestRow.deleted_at.is_(None)
    active_since = now - timedelta(seconds=max(5, settings.judge_node_active_window_seconds))
    contest_ids = select(ContestRow.contest_id).where(active_contest)
    submissions_active = SubmissionRow.contest_id.in_(contest_ids)
    jobs_active = JudgeJobRow.contest_id.in_(contest_ids)
    rejudges_active = RejudgingRow.contest_id.in_(contest_ids)

    def count(db, table, *conditions):
        return db.scalar(select(func.count()).select_from(table).where(*conditions))

    with SessionLocal() as db:
        contest_status = grouped(db, ContestRow.status, active_contest)
        submission_status = grouped(db, SubmissionRow.status, submissions_active)
        judge_job_status = grouped(db, JudgeJobRow.status, jobs_active)
        rejudge_status = grouped(db, RejudgingRow.status, rejudges_active)
        summary = {
            "contests": sum(contest_status.values()),
            "active_contests": contest_status.get("running", 0),
            "teams": count(db, ParticipantTeamRow, ParticipantTeamRow.contest_id.in_(contest_ids)),
            "participants": count(db, TeamMemberRow, TeamMemberRow.contest_id.in_(contest_ids)),
            "problems": count(db, ProblemRow, ProblemRow.contest_id.in_(contest_ids)),
            "submissions": sum(submission_status.values()),
            "rejudges": sum(rejudge_status.values()),
            "judge_jobs": sum(judge_job_status.values()),
            "active_judge_nodes": count(db, JudgeNodeRow, JudgeNodeRow.last_heartbeat_at >= active_since),
            "queued_judge_jobs": judge_job_status.get("pending", 0),
        }
        breakdowns = {
            "contest_status": contest_status,
            "contest_visibility": grouped(db, ContestRow.visibility, active_contest),
            "contest_scoring_mode": grouped(db, ContestRow.scoring_mode, active_contest),
            "submission_status": submission_status,
            "submission_language": grouped(db, SubmissionRow.language, submissions_active),
            "submission_kind": grouped(db, SubmissionRow.submission_kind, submissions_active),
            "judge_job_status": judge_job_status,
            "rejudge_status": rejudge_status,
        }
        series = {
            "contests": activity(db, ContestRow.created_at, start, days, active_contest),
            "submissions": activity(db, SubmissionRow.submitted_at, start, days, submissions_active),
            "rejudges": activity(db, RejudgingRow.created_at, start, days, rejudges_active),
        }
        recent = {
            "contests": [
                {"id": ident, "title": title, "status": status, "at": utc_timestamp(at)}
                for ident, title, status, at in db.execute(
                    select(ContestRow.contest_id, ContestRow.title, ContestRow.status, ContestRow.created_at)
                    .where(active_contest).order_by(ContestRow.created_at.desc(), ContestRow.contest_id.desc()).limit(12)
                )
            ],
        }
    response.headers["Cache-Control"] = "no-store"
    return {"data": {"service": "contest", "generated_at": now.isoformat(), "window_days": days,
                     "summary": summary, "breakdowns": breakdowns, "series": series, "recent": recent}}
