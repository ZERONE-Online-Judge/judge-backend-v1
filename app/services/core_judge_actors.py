"""Resolve persisted Contest judge actors for the authenticated Admin bridge."""

from sqlalchemy import and_, literal, null, select, union_all
from sqlalchemy.orm import Session

from app.models import new_id
from app.orm_models import (
    CoreJudgeDispatchRow as Dispatch,
    JudgeJobActorReceiptRow as Receipt,
    JudgeJobRow as Job,
    SubmissionRow as Submission,
    VerificationTaskRow as VerificationTask,
    VerificationTrialRow as VerificationTrial,
)


def record_actor_receipt(db: Session, job: Job, account_id: str | None):
    # A retry keeps the same judge job for queue and lease compatibility, but
    # needs a separate requester reference so old Core records stay attributed.
    job.actor_receipt_id = new_id()
    db.add(Receipt(receipt_id=job.actor_receipt_id, job=job, account_id=account_id))


def resolve_judge_actors(db: Session, source_job_ids: list[str], core_job_ids: list[str]):
    actors = {"actor_reference_version": 1, "source_jobs": {}, "core_jobs": {}}
    if not source_job_ids and not core_job_ids:
        return actors

    # Match legacy Core dispatches only while their original Contest lease owns
    # the job. A submission can have separate attempts and staged rejudges.
    refs = union_all(
        select(
            Receipt.receipt_id.label("reference_id"), Receipt.judge_job_id.label("job_id"),
            Receipt.receipt_id.label("receipt_id"), literal("source_jobs").label("group_name"),
        ).where(Receipt.receipt_id.in_(source_job_ids)),
        select(
            Job.judge_job_id, Job.judge_job_id, null(), literal("source_jobs"),
        ).where(Job.judge_job_id.in_(source_job_ids)),
        select(Dispatch.dispatch_id, Dispatch.job_id, Job.actor_receipt_id, literal("core_jobs")).join(
            Job,
            and_(Job.judge_job_id == Dispatch.job_id, Job.status == "running", Job.lease_token == Dispatch.lease_token),
        ).where(Dispatch.dispatch_id.in_(core_job_ids)),
    ).subquery()

    rows = db.execute(
        select(
            refs.c.group_name, refs.c.reference_id, Submission.submission_kind,
            Receipt.receipt_id, Receipt.account_id,
            VerificationTask.analysis_id, VerificationTask.created_by,
            VerificationTask.requester_account_id,
        )
        .select_from(refs)
        .join(Job, Job.judge_job_id == refs.c.job_id)
        .join(Submission, and_(Submission.submission_id == Job.submission_id, Submission.contest_id == Job.contest_id))
        .outerjoin(Receipt, and_(Receipt.receipt_id == refs.c.receipt_id, Receipt.judge_job_id == Job.judge_job_id))
        .outerjoin(VerificationTrial, VerificationTrial.submission_id == Submission.submission_id)
        .outerjoin(VerificationTask, and_(
            VerificationTask.analysis_id == VerificationTrial.analysis_id,
            VerificationTask.contest_id == Submission.contest_id,
            VerificationTask.problem_id == Submission.problem_id,
        ))
    )
    for group, reference, kind, receipt, account_id, task, created_by, task_account_id in rows:
        if receipt is None and kind == "verification_trial" and task is not None:
            if task_account_id is None and created_by is None:
                actors[group][reference] = {"kind": "system"}
            account_id = task_account_id
        if account_id:
            actors[group][reference] = {"kind": "person", "account_id": account_id}
    return actors
