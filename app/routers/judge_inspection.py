"""Private Contest bridge for inspection of a single recorded judge job."""

import hashlib
from types import SimpleNamespace

from fastapi import APIRouter, HTTPException
from minio.error import MinioException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from urllib3.exceptions import HTTPError

from app.orm_models import (
    JudgeJobActorReceiptRow,
    JudgeJobRow,
    RejudgingItemRow,
    SubmissionRow,
    TestcaseRow,
    TestcaseSetRow,
    VerificationExecutionRow,
)
from app.services import rejudging
from app.services.storage import object_storage
from app.services.store import store
from app.submission_catalog import current

router = APIRouter()
PREVIEW = 64 * 1024


class Target(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reference: str = Field(min_length=1, max_length=36)
    submission_id: str | None = Field(default=None, max_length=36)
    source_sha: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    case_index: int | None = Field(default=None, ge=1)
    testcase_id: str | None = Field(default=None, max_length=36)
    input_sha256: str | None = Field(default=None, max_length=64)
    output_sha256: str | None = Field(default=None, max_length=64)


class Retry(Target):
    actor_id: str = Field(min_length=1, max_length=64)
    email: str = Field(min_length=1, max_length=255)
    display_name: str = Field(min_length=1, max_length=120)
    reason: str = Field(min_length=1, max_length=500)


def resolve(db, body):
    receipt = db.get(JudgeJobActorReceiptRow, body.reference)
    job = db.get(JudgeJobRow, receipt.judge_job_id if receipt else body.reference)
    sub = db.get(SubmissionRow, job.submission_id) if job else None
    if (
        not sub
        or sub.contest_id != job.contest_id
        or sub.submission_kind not in {"participant", "operator_test", "mock_judging"}
        or (body.submission_id and body.submission_id != sub.submission_id)
    ):
        raise HTTPException(404, "이 채점 기록에 연결된 대회 제출을 찾을 수 없습니다.")
    if body.source_sha and hashlib.sha256(sub.source_code.encode()).hexdigest() != body.source_sha:
        raise HTTPException(409, "제출 코드가 채점 당시와 다릅니다.")
    return sub, job


def disabled(db, sub, job, body):
    if job.actor_receipt_id and job.actor_receipt_id != body.reference:
        return "이전 실행 기록입니다. 최근 기록에서 재채점해 주세요."
    if not current(sub):
        return "이전 채점 환경의 제출은 재채점할 수 없습니다."
    if db.get(VerificationExecutionRow, sub.submission_id):
        return "검증 코드는 문제 관리에서 다시 채점해 주세요."
    if (
        sub.status not in rejudging.FINAL
        or job.status in {"pending", "running"}
        or db.scalar(
            select(RejudgingItemRow.rejudging_item_id)
            .where(RejudgingItemRow.active_submission_id == sub.submission_id)
            .limit(1)
        )
    ):
        return "채점 중이거나 재채점 결과 반영을 기다리는 제출입니다."
    return None


def preview(key, checksum):
    size = object_storage.size_bytes(key)
    if size is None:
        return None
    with object_storage.open_reader(key, length=PREVIEW) as stream:
        raw = stream.read(PREVIEW)
    if len(raw) != min(PREVIEW, size) or (size <= PREVIEW and hashlib.sha256(raw).hexdigest() != checksum):
        return None
    return {"text": raw.decode("utf-8", "replace"), "bytes": size, "truncated": size > len(raw)}


@router.post("/judge-inspection")
def inspect(body: Target):
    with store._session() as db:
        sub, job = resolve(db, body)
        data = {
            "submission_id": sub.submission_id,
            "source_code": sub.source_code,
            "language": sub.language,
            "reason_disabled": disabled(db, sub, job, body),
            "selected": body.case_index,
        }
        if body.case_index is None:
            return {"data": data}
        # Never use the currently active set as an approximation of an earlier one.
        case = (
            db.execute(
                select(TestcaseRow, TestcaseSetRow.version)
                .join(TestcaseSetRow)
                .where(
                    TestcaseSetRow.problem_id == sub.problem_id,
                    TestcaseRow.testcase_id == body.testcase_id,
                    TestcaseRow.display_order == body.case_index,
                    TestcaseRow.input_sha256 == body.input_sha256,
                    TestcaseRow.output_sha256 == body.output_sha256,
                )
            ).one_or_none()
            if body.testcase_id
            else None
        )
        if case:
            row, data["version"] = case
            files = {
                "input": (row.input_storage_key, row.input_sha256),
                "expected": (row.output_storage_key, row.output_sha256),
            }
        else:
            files = {}
            data["notice"] = "채점 당시 테스트 파일을 확인할 수 없어 저장된 기록만 표시합니다."
    for field, (key, checksum) in files.items():
        try:
            data[field] = preview(key, checksum)
        except (OSError, ValueError, MinioException, HTTPError):
            data[field] = None
        if data[field] is None:
            data["notice"] = "채점 당시의 테스트 파일을 읽을 수 없습니다."
    return {"data": data}


@router.post("/judge-rejudge", status_code=202)
def retry(body: Retry):
    with store._session() as db:
        sub, job = resolve(db, body)
        blocked = disabled(db, sub, job, body)
        if blocked:
            raise HTTPException(409, blocked)
        cid, sid = sub.contest_id, sub.submission_id
    actor = SimpleNamespace(sso_account_id=body.actor_id, email=body.email, display_name=body.display_name)
    batch = rejudging.create(store, cid, submission_id=sid, reason=body.reason, actor=actor)
    return {"data": {"id": batch["rejudging_id"], "status": batch["status"], "submission_id": sid}}
