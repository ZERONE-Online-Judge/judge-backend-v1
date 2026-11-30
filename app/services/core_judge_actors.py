"""Resolve persisted Contest judge actors for the authenticated Admin bridge."""

from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy import and_, literal, select, union_all
from sqlalchemy.orm import Session

from app.orm_models import (
    CoreJudgeDispatchRow as Dispatch,
    JudgeJobRow as Job,
    RejudgingItemRow as RejudgingItem,
    RejudgingRow as Rejudging,
    StaffAccountRow as Staff,
    SubmissionRow as Submission,
    TeamMemberRow as Member,
    VerificationTaskRow as VerificationTask,
    VerificationTrialRow as VerificationTrial,
)


EMAIL = TypeAdapter(EmailStr)


def person(email: str | None) -> dict[str, str] | None:
    if not email:
        return None
    try:
        return {"kind": "person", "email": EMAIL.validate_python(email).lower()}
    except ValidationError:
        return None


def resolve_judge_actors(db: Session, source_job_ids: list[str], core_job_ids: list[str]):
    actors = {"source_jobs": {}, "core_jobs": {}}
    if not source_job_ids and not core_job_ids:
        return actors

    # Match legacy Core dispatches only while their original Contest lease owns
    # the job. A submission can have separate attempts and staged rejudges.
    refs = union_all(
        select(
            Job.judge_job_id.label("reference_id"), Job.judge_job_id.label("job_id"),
            literal("source_jobs").label("group_name"),
        ).where(Job.judge_job_id.in_(source_job_ids)),
        select(Dispatch.dispatch_id, Dispatch.job_id, literal("core_jobs")).join(
            Job,
            and_(Job.judge_job_id == Dispatch.job_id, Job.status == "running", Job.lease_token == Dispatch.lease_token),
        ).where(Dispatch.dispatch_id.in_(core_job_ids)),
    ).subquery()

    rows = db.execute(
        select(
            refs.c.group_name, refs.c.reference_id, Submission.submission_kind,
            Submission.submitted_by_email, Member.email, RejudgingItem.rejudging_item_id,
            Rejudging.requested_by_email, Staff.email,
        )
        .select_from(refs)
        .join(Job, Job.judge_job_id == refs.c.job_id)
        .join(Submission, and_(Submission.submission_id == Job.submission_id, Submission.contest_id == Job.contest_id))
        .outerjoin(Member, and_(Member.team_member_id == Submission.team_member_id, Member.contest_id == Job.contest_id))
        .outerjoin(RejudgingItem, RejudgingItem.judge_job_id == Job.judge_job_id)
        .outerjoin(Rejudging, and_(Rejudging.rejudging_id == RejudgingItem.rejudging_id, Rejudging.contest_id == Job.contest_id))
        .outerjoin(VerificationTrial, VerificationTrial.submission_id == Submission.submission_id)
        .outerjoin(VerificationTask, and_(
            VerificationTask.analysis_id == VerificationTrial.analysis_id,
            VerificationTask.contest_id == Submission.contest_id,
            VerificationTask.problem_id == Submission.problem_id,
        ))
        .outerjoin(Staff, Staff.staff_account_id == VerificationTask.created_by)
    )
    for group, reference, kind, submitted_by, participant, rejudging_item, requester, verifier in rows:
        actor = None
        if rejudging_item is not None:
            actor = person(requester)
        elif kind == "participant":
            actor = person(participant)
        elif kind in {"operator_test", "participant_preview"}:
            actor = person(submitted_by)
        elif kind == "verification_trial":
            actor = person(verifier) or {"kind": "system"}
        if actor:
            actors[group][reference] = actor
    return actors
