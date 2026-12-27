"""Project only the participant's own row from each released division board."""
from datetime import timezone

from sqlalchemy import func, select

from app.models import now_utc
from app.orm_models import ContestRow, ContestDivisionRow, TeamMemberRow, ParticipantTeamRow, SubmissionRow
from app.services.contest_visibility import contest_has_ended, contest_is_public


def _instant(value):
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def result(board, team_id):
    if not board or board["frozen"] or (board.get("release") or {}).get("mode") != "all":
        return {}
    row = next((r for r in board["rows"] if r["team_id"] == team_id), None)
    if not row or row.get("is_revealed") is False:
        return {}
    rank = row["rank"]
    return {
        "rank": rank,
        "teams": len(board["rows"]),
        "medal": {1: "gold", 2: "silver", 3: "bronze"}.get(rank),
        "score": row["total_score"] if board["scoring_mode"] == "ioi" else row["solved"],
    }


def history(store, email, *, public):
    # An invitation by itself is not proof of participation.
    submitted = select(SubmissionRow.submission_id).where(
        SubmissionRow.team_member_id == TeamMemberRow.team_member_id,
        SubmissionRow.contest_id == ContestRow.contest_id,
        SubmissionRow.submission_kind == "participant",
    ).exists()
    statement = (
        select(ContestRow, ContestDivisionRow.name, ParticipantTeamRow.division_id,
               ParticipantTeamRow.participant_team_id)
        .select_from(TeamMemberRow)
        .join(ContestRow, TeamMemberRow.contest_id == ContestRow.contest_id)
        .join(ParticipantTeamRow, ParticipantTeamRow.participant_team_id == TeamMemberRow.participant_team_id)
        .join(ContestDivisionRow, ContestDivisionRow.division_id == ParticipantTeamRow.division_id)
        .where(func.lower(TeamMemberRow.email) == email.lower(), ContestRow.deleted_at.is_(None),
               ContestRow.status.not_in(("draft", "schedule_tbd", "scheduled")),
               ContestRow.start_at <= now_utc(), ParticipantTeamRow.withdrawn.is_(False),
               TeamMemberRow.last_login_at.is_not(None) | submitted)
        .order_by(ContestRow.start_at.desc(), ContestRow.contest_id)
    )
    candidates = []
    with store._session() as db:
        for contest, division, division_id, team_id in db.execute(statement):
            ended = contest_has_ended(contest)
            access = contest.scoreboard_access_after_end
            if public and (not ended or not contest_is_public(contest) or access != "public"):
                continue
            item = {"title": contest.title, "division": division, "scoring": contest.scoring_mode,
                    "start": _instant(contest.start_at).isoformat(), "ended": ended}
            candidates.append((contest.contest_id, division_id, team_id, access, item))

    # The scoreboard reader opens its own session. Release the membership
    # query's connection before requesting any boards.
    records = []
    for contest_id, division_id, team_id, access, item in candidates:
        if item["ended"] and access in ("participants", "public"):
            board = store.scoreboard_rows(contest_id, division_id, public_view=True)
            item.update(result(board, team_id))
        if not public or "rank" in item:
            records.append(item)
    return {"contests": records}
