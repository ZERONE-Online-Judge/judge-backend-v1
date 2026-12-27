from app.services.profile_history import history, result
from app.orm_models import ContestRow, TeamMemberRow, ParticipantTeamRow
from app.models import now_utc
from app.services.store import store
from tests.test_rejudging_notifications import database, finished, leased, participant


def test_profile_limits(database, participant, monkeypatch):
    def lookup(public=True):
        return history(store, "author@example.com", public=public)["contests"]

    assert not lookup()
    assert "rank" not in lookup(False)[0]
    assert not history(store, "stranger@example.com", public=False)["contests"]
    with database() as db:
        row = db.get(ContestRow, "contest")
        row.status = "ended"
        row.scoreboard_access_after_end = "participants"
        db.commit()
    board = dict(frozen=False, release={"mode": "all"}, scoring_mode="ioi",
                 rows=[dict(rank=2, team_id="team", total_score=87, team_name="private")])
    monkeypatch.setattr(store, "scoreboard_rows", lambda cid, did, public_view: board if public_view else None)
    assert not lookup()
    assert lookup(False)[0]["medal"] == "silver"
    with database() as db:
        db.get(ContestRow, "contest").scoreboard_access_after_end = "public"
        db.commit()
    assert lookup()[0]["score"] == 87 and "private" not in str(lookup())
    board["release"]["mode"] = "partial"
    assert not lookup() and "rank" not in lookup(False)[0]
    board["release"]["mode"] = "all"
    with database() as db:
        db.get(ContestRow, "contest").visibility_after_end = "private"
        db.commit()
    assert not lookup()
    with database() as db:
        db.get(ParticipantTeamRow, "team").withdrawn = True
        db.commit()
    assert not lookup(False)


def test_podium_matches_released_rank():
    board = dict(frozen=False, release={"mode": "all"}, scoring_mode="icpc",
                 rows=[dict(rank=i, team_id=str(i), solved=7) for i in range(1, 5)])
    for i, medal in enumerate(["gold", "silver", "bronze", None], 1):
        assert result(board, str(i)) == dict(rank=i, medal=medal, teams=4, score=7)
    board["frozen"] = True
    assert not result(board, "1")


def test_profile_projects_only_own_result_from_real_board(database, participant):
    with database() as db:
        contest = db.get(ContestRow, "contest")
        contest.status = "ended"
        contest.scoreboard_access_after_end = "public"
        contest.scoreboard_release_mode = "immediate"
        db.get(TeamMemberRow, "teammate").last_login_at = now_utc()
        db.commit()
    own = history(store, "author@example.com", public=True)["contests"]
    teammate = history(store, "teammate@example.com", public=True)["contests"]
    assert len(own) == 1 and own == teammate
    assert own[0]["teams"] == 2 and own[0]["rank"] >= 1
    assert set(own[0]) == {"title", "division", "start", "scoring", "ended", "medal", "rank", "teams", "score"}
