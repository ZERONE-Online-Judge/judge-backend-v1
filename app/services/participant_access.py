"""Contest-only restrictions; account sessions and stored results remain intact."""
from datetime import timezone

from app.models import ProblemRestriction
from app.services.contest_visibility import contest_has_ended
from app.services.errors import AppError


def _strongest_problem_restriction(*restrictions) -> ProblemRestriction:
    if ProblemRestriction.VIEW_AND_SUBMIT in restrictions:
        return ProblemRestriction.VIEW_AND_SUBMIT
    if ProblemRestriction.SUBMIT_ONLY in restrictions:
        return ProblemRestriction.SUBMIT_ONLY
    return ProblemRestriction.NONE


def effective_problem_restriction(contest, team, member) -> ProblemRestriction:
    if contest is None or contest_has_ended(contest):
        return ProblemRestriction.NONE
    return _strongest_problem_restriction(team.problem_restriction, member.problem_restriction)


def participant_problem_policy_payload(contest, team, member) -> dict:
    team_payload = team.model_dump(mode="json")
    member_payload = member.model_dump(mode="json")
    if contest is None or contest_has_ended(contest):
        team_payload["problem_restriction"] = ProblemRestriction.NONE.value
        member_payload["problem_restriction"] = ProblemRestriction.NONE.value
        for teammate in team_payload["members"]:
            teammate["problem_restriction"] = ProblemRestriction.NONE.value
    restriction = _strongest_problem_restriction(
        team_payload["problem_restriction"], member_payload["problem_restriction"],
    )
    return {"team": team_payload, "member": member_payload, "problem_restriction": restriction.value}


def require_problem_access(contest, team, member, *, submitting: bool = False) -> None:
    restriction = effective_problem_restriction(contest, team, member)
    if submitting and restriction != ProblemRestriction.NONE:
        raise AppError(403, "participant_submission_restricted",
                       "대회 운영진이 문제 제출을 제한했습니다.",
                       {"problem_restriction": restriction.value})
    if restriction == ProblemRestriction.VIEW_AND_SUBMIT:
        raise AppError(403, "participant_problem_view_restricted",
                       "대회 운영진이 문제 열람과 제출을 제한했습니다.",
                       {"problem_restriction": restriction.value})


def require_participant_access(team, member) -> None:
    if getattr(team, "withdrawn", False):
        withdrawn_at = team.withdrawn_at
        if withdrawn_at is not None and withdrawn_at.tzinfo is None:
            withdrawn_at = withdrawn_at.replace(tzinfo=timezone.utc)
        raise AppError(403, "participant_access_blocked",
            "기권 처리된 팀은 이 대회에 접근할 수 없습니다. 운영진에게 문의해 주세요.",
            {"scope": "team", "withdrawn": True, "reason": team.withdrawal_reason,
             "blocked_at": withdrawn_at.isoformat() if withdrawn_at else None})
    for scope, target in (("team", team), ("member", member)):
        if target.access_blocked:
            blocked_at = target.access_blocked_at
            if blocked_at is not None and blocked_at.tzinfo is None:
                blocked_at = blocked_at.replace(tzinfo=timezone.utc)
            raise AppError(403, "participant_access_blocked",
                "운영진이 이 대회의 접근을 차단했습니다. 운영진에게 문의해 주세요.",
                {"scope": scope, "reason": target.access_block_reason,
                 "blocked_at": blocked_at.isoformat() if blocked_at else None})
