from datetime import datetime, timedelta, timezone
from importlib import import_module
from uuid import uuid4

from sqlalchemy import select

from app.models import ContestStatus
from app.orm_models import MailQueueItemRow, StaffAccountRow, TeamMemberRow
from app.services.mail_logs import mail_log_preview
from app.services.store import store
from tests.contest_fixtures import set_contest_schedule


store_module = import_module("app.services.store")


def _reminders(contest_id):
    with store._session() as db:
        rows = db.scalars(select(MailQueueItemRow).where(
            MailQueueItemRow.contest_id == contest_id,
            MailQueueItemRow.mail_type.in_([
                f"{prefix}_{window}"
                for prefix in ("contest_reminder", "contest_operator_reminder")
                for window in ("24h", "1h", "10m")
            ]),
        )).all()
        return {(row.mail_type, row.recipient_email): row for row in rows}


def test_operator_and_participant_reminder_recipient_cutoff(monkeypatch):
    now = datetime(2031, 10, 20, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(store_module, "now_utc", lambda: now)
    starts_at = now + timedelta(days=2)
    marker = uuid4().hex
    contest = store.create_contest("다음 대회", "ZOJ", "", starts_at, status=ContestStatus.OPEN)
    cid = contest.contest_id
    division = store.create_contest_division(cid, "A", "일반부")
    owner = f"owner-{marker}@example.com"
    reviewer = f"reviewer-{marker}@example.com"
    late_operator = f"operator-{marker}@example.com"
    leader = f"leader-{marker}@example.com"
    late_member = f"member-{marker}@example.com"
    internal_operator = f"operator-test+{marker}@example.com"
    store.upsert_contest_operator(cid, owner, "총괄", ["master"])
    team = store.create_participant_team(cid, division.division_id, "도전", "대표", leader, [])
    assert _reminders(cid) == {}
    store.enqueue_due_contest_reminders()
    assert _reminders(cid) == {}

    now = starts_at - timedelta(hours=24)
    store.upsert_contest_operator(cid, reviewer, "검수진", ["audit_viewer"])
    store.upsert_contest_operator(cid, internal_operator, "내부 확인", ["audit_viewer"])
    now += timedelta(microseconds=1)
    store.upsert_contest_operator(cid, late_operator, "추가 운영진", ["audit_viewer"])
    store.update_contest_operator(cid, reviewer, "이름만 변경", ["audit_viewer"])
    store.add_team_member(cid, team.participant_team_id, "추가 참가자", late_member)
    store.enqueue_due_contest_reminders()
    expected = {
        ("contest_operator_reminder_24h", owner),
        ("contest_operator_reminder_24h", reviewer),
        ("contest_reminder_24h", leader),
    }
    assert set(_reminders(cid)) == expected

    now = starts_at - timedelta(hours=1)
    store.enqueue_due_contest_reminders()
    for address in (owner, reviewer, late_operator):
        expected.add(("contest_operator_reminder_1h", address))
    for address in (leader, late_member):
        expected.add(("contest_reminder_1h", address))
    assert set(_reminders(cid)) == expected

    now = starts_at - timedelta(minutes=10)
    store.enqueue_due_contest_reminders()
    for address in (owner, reviewer, late_operator):
        expected.add(("contest_operator_reminder_10m", address))
    for address in (leader, late_member):
        expected.add(("contest_reminder_10m", address))
    before = _reminders(cid)
    assert set(before) == expected
    store.enqueue_due_contest_reminders()
    assert {key: row.mail_queue_id for key, row in _reminders(cid).items()} == {key: row.mail_queue_id for key, row in before.items()}

    reminders = [before[(f"contest_operator_reminder_{window}", owner)] for window in ("24h", "1h", "10m")]
    assert len({row.body_text.splitlines()[1] for row in reminders}) == 3
    for row in reminders:
        assert "운영진 안내" in row.subject
        assert "2031년 10월 22일 09:00 KST" in row.body_text
        assert f"/operator/contests/{cid}" in row.body_text
        assert "대회 운영 화면 열기" in row.body_html
        assert "팀: " not in row.body_text
        assert mail_log_preview(row.mail_queue_id, contest_id=cid)["body_text"] == row.body_text
    assert "로그인 상태와 참가 유형" in before[("contest_reminder_10m", leader)].body_text

    store.remove_contest_operator(cid, reviewer)
    assert all(row.status == "canceled" for (_, address), row in _reminders(cid).items() if address == reviewer)
    store.enqueue_due_contest_reminders()
    assert len(_reminders(cid)) == len(expected)


def test_revised_start_uses_its_cutoff_and_legacy_invites_need_scoped_evidence(monkeypatch):
    now = datetime(2032, 10, 20, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(store_module, "now_utc", lambda: now)
    starts_at = now + timedelta(hours=12)
    marker = uuid4().hex
    contest = store.create_contest("변경 대회", "ZOJ", "", starts_at, status=ContestStatus.OPEN)
    cid = contest.contest_id
    early_owner = f"early-owner-{marker}@example.com"
    unknown_operator = f"unknown-operator-{marker}@example.com"
    confirmed_member = f"confirmed-{marker}@example.com"
    unknown_member = f"unknown-{marker}@example.com"
    store.upsert_contest_operator(cid, early_owner, "총괄", ["master"])
    unknown = store.upsert_contest_operator(cid, unknown_operator, "운영진", ["audit_viewer"])
    division = store.create_contest_division(cid, "A", "일반부")
    team = store.create_participant_team(cid, division.division_id, "참가팀", "대표", confirmed_member, [("참가자", unknown_member)])
    invite = store.enqueue_mail("participant_invited", confirmed_member, "이전 기록", "초대", contest_id=cid)
    unrelated = store.enqueue_mail("contest_operator_assigned", unknown_operator, "다른 기록", "초대")
    with store._session() as db:
        db.get(StaffAccountRow, unknown.staff_account_id).contest_invited_at = {}
        for member in team.members:
            db.get(TeamMemberRow, member.team_member_id).invited_at = None
        for row in (invite, unrelated):
            db.get(MailQueueItemRow, row.mail_queue_id).created_at = now
        db.commit()
    store.enqueue_due_contest_reminders()
    assert _reminders(cid) == {}

    starts_at += timedelta(days=1)
    set_contest_schedule(cid, start_at=starts_at, freeze_at=starts_at + timedelta(hours=2), end_at=starts_at + timedelta(hours=3))
    now = starts_at - timedelta(hours=24)
    store.enqueue_due_contest_reminders()
    assert set(_reminders(cid)) == {("contest_operator_reminder_24h", early_owner), ("contest_reminder_24h", confirmed_member)}

    now = starts_at - timedelta(minutes=10)
    store.enqueue_due_contest_reminders()
    reminders = _reminders(cid)
    assert ("contest_operator_reminder_10m", unknown_operator) in reminders
    assert ("contest_reminder_10m", unknown_member) in reminders
    assert ("contest_operator_reminder_24h", unknown_operator) not in reminders
    assert ("contest_reminder_24h", unknown_member) not in reminders
