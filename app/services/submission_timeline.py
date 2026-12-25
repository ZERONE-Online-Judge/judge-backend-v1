"""Contest staff projection of the published attempt, without agent or test data."""

import ssl
from datetime import UTC, datetime
from functools import lru_cache
from urllib.parse import quote

import httpx
from pydantic import BaseModel, Field, FiniteFloat
from sqlalchemy import or_, select

from app.orm_models import JudgeJobRow as Job
from app.orm_models import RejudgingItemRow as Item
from app.orm_models import RejudgingRow as Batch
from app.orm_models import SubmissionRow as Submission
from app.services.errors import not_found
from app.services.submission_status import PENDING
from app.settings import settings


class Sample(BaseModel):
    at: FiniteFloat
    current: int = Field(ge=0)


class Progress(BaseModel):
    # Explicit, nested allowlist. Never relay arbitrary Core response fields.
    preparing_at: FiniteFloat | None = None
    judging_at: FiniteFloat | None = None
    finished_at: FiniteFloat | None = None
    current: int | None = Field(default=None, ge=0)
    total: int | None = Field(default=None, ge=0)
    points: list[Sample] = Field(default_factory=list, max_length=120)


def epoch(value: datetime):
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).timestamp()


def snapshot(store, contest_id, submission_id):
    with store._session() as db:
        sub = db.execute(
            select(
                Submission.submitted_at,
                Submission.status_updated_at,
                Submission.status,
                Submission.progress_current,
                Submission.progress_total,
            ).where(Submission.contest_id == contest_id, Submission.submission_id == submission_id)
        ).one_or_none()
        if not sub:
            raise not_found()
        # Pending and cancelled candidates must never replace the official graph.
        job = db.execute(
            select(
                Job.judge_job_id,
                Job.actor_receipt_id,
                Job.created_at,
                Batch.decided_at,
                Item.candidate_result["status_updated_at"].as_string().label("completed"),
            )
            .outerjoin(Item, Item.judge_job_id == Job.judge_job_id)
            .outerjoin(Batch, Batch.rejudging_id == Item.rejudging_id)
            .where(
                Job.submission_id == submission_id,
                Job.contest_id == contest_id,
                or_(
                    Item.judge_job_id.is_(None),
                    (Batch.contest_id == contest_id) & (Batch.status == "applied"),
                ),
            )
            .order_by(Batch.decided_at.desc().nulls_last(), Job.created_at.desc())
            .limit(1)
        ).one_or_none()
    rejudged = bool(job and job.decided_at)
    finished = sub.status not in PENDING
    completed = (
        datetime.fromisoformat(job.completed) if rejudged and job.completed else sub.status_updated_at
    )
    local = {
        "requested_at": epoch(job.created_at if rejudged else sub.submitted_at),
        "rejudged": rejudged,
        "status": sub.status,
        "finished_at": epoch(completed) if finished else None,
        "total": sub.progress_total,
        "current": sub.progress_current,
    }
    reference = (job.actor_receipt_id or job.judge_job_id) if job and sub.status != "waiting" else None
    return local, reference


@lru_cache(maxsize=2)
def tls_context(cafile):
    return ssl.create_default_context(cafile=cafile)


async def samples(reference):
    if not reference or not settings.core_judge_enabled:
        return None
    url = (
        settings.core_judge_api_url.rstrip("/")
        + "/judge/v1/contest/progress-history/"
        + quote(reference, safe="")
    )
    try:
        async with httpx.AsyncClient(
            verify=tls_context(settings.core_judge_ca_file), timeout=2.0
        ) as client:
            response = await client.get(
                url, headers={"Authorization": f"Bearer {settings.core_judge_token.get_secret_value()}"}
            )
            response.raise_for_status()
            return Progress.model_validate(response.json()["data"])
    except (httpx.HTTPError, KeyError, TypeError, ValueError, OSError):
        # History can expire independently of the contest and its submissions.
        return None


async def timeline(local, reference):
    data = await samples(reference)
    view = {**local, "preparing_at": None, "judging_at": None, "points": []}
    if data:
        view.update(
            preparing_at=data.preparing_at,
            judging_at=data.judging_at,
            total=data.total or local["total"],
            points=[p.model_dump() for p in data.points],
        )
        if data.current is not None:
            view["current"] = data.current
        if local["finished_at"] is not None and data.finished_at is not None:
            view["finished_at"] = data.finished_at
    if local["status"] == "accepted" and view["total"]:
        view["current"] = view["total"]
    return view
