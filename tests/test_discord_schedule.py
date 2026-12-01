from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import new_id
from app.orm_models import ContestDiscordEventRow, ContestDiscordWebhookRow, ContestRow
from app.services import discord_schedule as schedule, discord_webhooks as discord


START = datetime(2030, 5, 20, 10, tzinfo=timezone.utc)
FREEZE = START + timedelta(minutes=35)
END = START + timedelta(minutes=55)
FIRST = "https://discord.com/api/webhooks/123456789012345678/Fake_webhook_credential_first"
SECOND = "https://discord.com/api/webhooks/876543210987654321/Fake_webhook_credential_second"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path}/discord-schedule.db")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(schedule, "SessionLocal", sessions)
    monkeypatch.setattr(discord, "SessionLocal", sessions)
    monkeypatch.setattr(discord.settings, "public_base_url", "https://contest.example.test")
    clock = SimpleNamespace(now=START - timedelta(hours=1))
    monkeypatch.setattr(schedule, "now_utc", lambda: clock.now)
    messages = []
    monkeypatch.setattr(discord, "_post", lambda path, message: (messages.append((path, message)) or 200, None))
    with sessions.begin() as db:
        db.add(ContestRow(contest_id="test", title="Contest @everyone", organization_name="ZOJ",
            overview="", status="scheduled", start_at=START, freeze_at=FREEZE, end_at=END,
            presentation_freeze_alert_minutes=[30, 10, 5], presentation_end_alert_minutes=[30, 10, 5]))
    yield sessions, clock, messages
    engine.dispose()


def _linked(sessions, url=FIRST, *, connected=True):
    path, fingerprint = discord._prepare_endpoint(url)
    with sessions.begin() as db:
        webhook = ContestDiscordWebhookRow(contest_id="test", name="채널",
            encrypted_url=discord._cipher().encrypt(path).decode("ascii"), endpoint_fingerprint=fingerprint,
            alerts_enabled_at=START - timedelta(hours=1))
        db.add(webhook)
        if connected:
            schedule.enqueue_connection(db, webhook)
        db.flush()
        return webhook.webhook_id


def test_connections_are_scoped_durable_and_only_sent_once(setup):
    sessions, _, messages = setup
    _linked(sessions)
    _linked(sessions, SECOND)
    assert not messages
    assert schedule.process_next()
    assert schedule.process_next()
    assert not schedule.process_next()
    assert {path for path, _ in messages} == {discord._webhook_path(FIRST), discord._webhook_path(SECOND)}
    for _, message in messages:
        assert message["allowed_mentions"] == {"parse": []}
        assert message["content"] == "대회 · Contest @everyone"
        embed = message["embeds"][0]
        assert embed["title"] == "Discord 웹훅 연결 · Contest @everyone"
        assert embed["url"] == "https://contest.example.test/operator/contests/test/board"
        assert "질문자" not in str(message)


def _tick():
    schedule.stage_due()
    return schedule.process_next()


def test_existing_scoreboard_offsets_start_freeze_and_end(setup):
    sessions, clock, messages = setup
    _linked(sessions, connected=False)
    with sessions.begin() as db:
        db.get(ContestRow, "test").presentation_end_alert_minutes = [65, 30, 10, 5]
    for minutes in (60, 30, 10):
        warning_at = START - timedelta(minutes=minutes)
        clock.now = warning_at - timedelta(milliseconds=1)
        assert not _tick()
        clock.now = warning_at
        assert _tick()
        assert not _tick()
    clock.now = START - timedelta(milliseconds=1)
    assert not _tick()
    clock.now = START
    assert _tick()
    assert not _tick()
    clock.now = FREEZE - timedelta(minutes=30)
    assert _tick()
    clock.now = FREEZE - timedelta(minutes=10)
    assert _tick()
    assert not _tick()
    clock.now = FREEZE - timedelta(minutes=5)
    assert _tick()
    clock.now = FREEZE
    assert _tick()
    clock.now = END - timedelta(minutes=10)
    assert _tick()
    clock.now = END - timedelta(minutes=5)
    assert _tick()
    clock.now = END - timedelta(seconds=1)
    assert not _tick()
    with sessions.begin() as db:
        db.get(ContestRow, "test").status = "ended"
    clock.now = END
    assert _tick()
    assert not _tick()
    assert all(message["content"] == "대회 · Contest @everyone" for _, message in messages)
    assert [message["embeds"][0]["description"] for _, message in messages] == [
        "대회 시작 1시간 전입니다.",
        "대회 시작 30분 전입니다.",
        "대회 시작 10분 전입니다.\n제출 마감 65분 전입니다.",
        "대회가 시작되었습니다.",
        "스코어보드 프리즈 30분 전입니다.",
        "스코어보드 프리즈 10분 전입니다.\n제출 마감 30분 전입니다.",
        "스코어보드 프리즈 5분 전입니다.",
        "스코어보드가 프리즈되었습니다.",
        "제출 마감 10분 전입니다.",
        "제출 마감 5분 전입니다.",
        "대회가 종료되었습니다.",
    ]


def test_start_warning_follows_the_updated_start_time(setup):
    sessions, clock, messages = setup
    _linked(sessions, connected=False)
    original_warning_at = START - timedelta(minutes=30)
    clock.now = original_warning_at - timedelta(seconds=1)
    assert not _tick()
    postponed_by = timedelta(minutes=15)
    with sessions.begin() as db:
        contest = db.get(ContestRow, "test")
        contest.start_at = START + postponed_by
        contest.presentation_freeze_alert_minutes = []
        contest.presentation_end_alert_minutes = []

    clock.now = original_warning_at
    assert _tick()  # Consumes the obsolete warning without sending it.
    assert not messages
    clock.now = original_warning_at + postponed_by
    assert _tick()
    assert not _tick()
    assert [message["embeds"][0]["description"] for _, message in messages] == [
        "대회 시작 30분 전입니다.",
    ]


def test_rotation_cancels_old_generation_and_does_not_backfill(setup):
    sessions, clock, messages = setup
    webhook_id = _linked(sessions)
    clock.now = START + timedelta(seconds=1)
    with sessions.begin() as db:
        row = db.get(ContestDiscordWebhookRow, webhook_id)
        path, fingerprint = discord._prepare_endpoint(SECOND)
        row.generation = new_id()
        row.encrypted_url = discord._cipher().encrypt(path).decode("ascii")
        row.endpoint_fingerprint = fingerprint
        schedule.enqueue_connection(db, row)
    assert _tick()
    assert not _tick()
    assert [path for path, _ in messages] == [discord._webhook_path(SECOND)]
    with sessions.begin() as db:
        schedule.delete_settings_events(db, [webhook_id])
    with sessions() as db:
        assert db.scalars(select(ContestDiscordEventRow)).all() == []


def test_current_settings_cancel_already_staged_warnings(setup):
    sessions, clock, messages = setup
    _linked(sessions, connected=False)
    original_warning_at = FREEZE - timedelta(minutes=30)
    clock.now = original_warning_at - timedelta(seconds=1)
    assert not _tick()
    with sessions.begin() as db:
        contest = db.get(ContestRow, "test")
        contest.scoreboard_freeze_mode = "live"
        contest.presentation_end_alert_minutes = []
    clock.now = original_warning_at
    assert _tick()  # consumes the obsolete staged job
    clock.now = FREEZE
    assert not _tick()
    clock.now = END - timedelta(minutes=10)
    assert not _tick()
    assert not messages


def test_ratelimit_retries_without_replaying_after_the_warning_expires(setup, monkeypatch):
    sessions, clock, messages = setup
    webhook_id = _linked(sessions, connected=False)
    clock.now = FREEZE - timedelta(minutes=30)
    monkeypatch.setattr(discord, "_post", lambda path, message: (429, 20))
    assert _tick()
    clock.now += timedelta(seconds=19)
    assert not _tick()
    clock.now += timedelta(seconds=1)
    monkeypatch.setattr(discord, "_post", lambda path, message: (messages.append(message) or 200, None))
    assert _tick()
    assert len(messages) == 1
    clock.now = FREEZE - timedelta(minutes=5)
    monkeypatch.setattr(discord, "_post", lambda path, message: (429, 45))
    assert _tick()
    clock.now += timedelta(seconds=45)
    assert not _tick()
    with sessions() as db:
        assert db.get(ContestDiscordWebhookRow, webhook_id) is not None


def test_worker_restart_does_not_replay_missed_scoreboard_events(setup):
    sessions, clock, messages = setup
    _linked(sessions, connected=False)
    clock.now = START + timedelta(seconds=6)
    assert not _tick()
    clock.now = FREEZE - timedelta(minutes=30)
    assert _tick()
    assert len(messages) == 1


def test_timing_lease_can_be_reclaimed_before_the_alert_expires(setup):
    sessions, clock, messages = setup
    _linked(sessions, connected=False)
    clock.now = START
    schedule.stage_due()
    abandoned = schedule._claim()
    assert abandoned is not None
    assert not schedule.process_next()
    clock.now += schedule.TIMING_LEASE
    assert schedule.process_next()
    assert not schedule.process_next()
    assert len(messages) == 1


def test_manually_ended_contest_skips_later_scheduled_end(setup):
    sessions, clock, messages = setup
    _linked(sessions, connected=False)
    with sessions.begin() as db:
        db.get(ContestRow, "test").status = "ended"
    clock.now = END - timedelta(seconds=1)
    assert not _tick()
    clock.now = END
    assert not _tick()
    assert not messages
