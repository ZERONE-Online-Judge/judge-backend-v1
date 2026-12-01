from datetime import timedelta
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, delete, select, update
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import now_utc
from app.orm_models import (
    ContestDiscordDeliveryRow as Delivery,
    ContestDiscordWebhookRow as Webhook,
    ContestDivisionRow,
    ContestQuestionRow,
    ContestRow,
    ParticipantTeamRow,
    TeamMemberRow,
)
from app.services import discord_webhooks as discord
from app.services.errors import AppError


FIRST_TOKEN = "Fake_webhook_credential_first"
SECOND_TOKEN = "Fake_webhook_credential_second"
FIRST_URL = f"https://discord.com/api/webhooks/123456789012345678/{FIRST_TOKEN}"
SECOND_URL = f"https://discord.com/api/webhooks/876543210987654321/{SECOND_TOKEN}"
THIRD_URL = "https://discord.com/api/webhooks/111110987654321111/Fake_webhook_credential_third"


@pytest.fixture
def db_sessions(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path}/discord.db")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(discord, "SessionLocal", sessions)
    monkeypatch.setattr(discord.settings, "public_base_url", "https://contest.example.test")
    with sessions.begin() as db:
        for contest_id in ("first", "second"):
            now = now_utc()
            db.add(ContestRow(contest_id=contest_id, title=f"Contest {contest_id}",
                organization_name="ZOJ", overview="", status="running",
                start_at=now, end_at=now, freeze_at=now))
            db.add(ContestDivisionRow(division_id=f"{contest_id}-group", contest_id=contest_id,
                code="A", name="Group"))
            db.add(ParticipantTeamRow(participant_team_id=f"{contest_id}-team", contest_id=contest_id,
                division_id=f"{contest_id}-group", team_name="Question Team"))
            db.add(TeamMemberRow(team_member_id=f"{contest_id}-member", contest_id=contest_id,
                participant_team_id=f"{contest_id}-team", role="leader", name="Question Author",
                email="never-forward@example.test"))
    yield sessions
    engine.dispose()


def question(db, identifier, contest_id="first", visibility="public", body="Question body"):
    row = ContestQuestionRow(contest_question_id=identifier, contest_id=contest_id,
        participant_team_id=f"{contest_id}-team", team_member_id=f"{contest_id}-member",
        title="Question title", body=body, visibility=visibility)
    db.add(row)
    discord.enqueue_question(db, row)


@pytest.mark.parametrize("url", [
    FIRST_URL.replace("https:", "http:"),
    FIRST_URL.replace("discord.com", "discord.com.evil.test"),
    FIRST_URL.replace("discord.com", "discord.com@127.0.0.1"),
    FIRST_URL.replace("discord.com", "discord.com:8443"),
    FIRST_URL.replace("api/", "api%2f"),
    FIRST_URL + "?thread_id=1",
    FIRST_URL + "#secret",
    FIRST_URL + "/messages",
    FIRST_URL.replace(FIRST_TOKEN, FIRST_TOKEN + "\nHeader: injected"),
])
def test_save_rejects_noncanonical_destination(db_sessions, url):
    with pytest.raises(AppError) as result:
        discord.add_settings("first", name="First destination", webhook_url=url)
    assert result.value.code == "board_discord_webhook_invalid"
    assert FIRST_TOKEN not in str(result.value)
    assert discord.list_settings("first") == []


def test_configurations_are_named_scoped_and_limit_duplicate_endpoints(db_sessions):
    first = discord.add_settings("first", name="  첫 번째  ", webhook_url=FIRST_URL)
    assert first == {"webhook_id": first["webhook_id"], "name": "첫 번째"}
    second = discord.add_settings("first", name="두 번째", webhook_url=SECOND_URL)
    other = discord.add_settings("second", name="다른 대회", webhook_url=FIRST_URL)
    assert discord.list_settings("first") == [first, second]
    assert discord.list_settings("second") == [other]
    for duplicate_url in (FIRST_URL.replace("/api/", "/api/v10/"), FIRST_URL.replace(FIRST_TOKEN, SECOND_TOKEN)):
        with pytest.raises(AppError) as duplicate:
            discord.add_settings("first", name="중복", webhook_url=duplicate_url)
        assert duplicate.value.code == "board_discord_webhook_duplicate"
    with pytest.raises(AppError) as duplicate:
        discord.update_settings("first", first["webhook_id"], name="변경", webhook_url=SECOND_URL)
    assert duplicate.value.code == "board_discord_webhook_duplicate"
    with pytest.raises(AppError) as foreign:
        discord.delete_settings("first", other["webhook_id"])
    assert foreign.value.status_code == 404
    with pytest.raises(AppError) as unnamed:
        discord.add_settings("first", name="  ", webhook_url=THIRD_URL)
    assert unnamed.value.code == "board_discord_webhook_name_invalid"
    for index in range(8):
        discord.add_settings("first", name=str(index), webhook_url=f"https://discord.com/api/webhooks/{987654321000000000 + index}/{FIRST_TOKEN}")
    with pytest.raises(AppError) as limit:
        discord.add_settings("first", name="초과", webhook_url=THIRD_URL)
    assert limit.value.code == "board_discord_webhook_limit"
    assert len(discord.list_settings("first")) == 10


@pytest.mark.parametrize("visibility,label", [("public", "전체 공개"), ("private", "비공개")])
def test_sends_question_details_without_account_email_or_mentions(db_sessions, monkeypatch, visibility, label):
    messages = []
    monkeypatch.setattr(discord, "_post", lambda *args: (messages.append(args) or 200, None))
    first = discord.add_settings("first", name="First destination", webhook_url=FIRST_URL)
    discord.add_settings("first", name="Second destination", webhook_url=SECOND_URL)
    with db_sessions.begin() as db:
        stored = db.get(Webhook, first["webhook_id"])
        assert FIRST_TOKEN not in stored.encrypted_url
        assert "123456789012345678" not in stored.endpoint_fingerprint
        question(db, "question-1", visibility=visibility, body="question body @everyone")
    assert messages == []
    assert discord.process_next()
    assert discord.process_next()
    assert not discord.process_next()
    assert {path for path, _ in messages} == {discord._webhook_path(url) for url in (FIRST_URL, SECOND_URL)}
    message = messages[0][1]
    assert messages[1][1] == message
    assert message["content"] == "대회 · Contest first\n새 대회 질문이 등록됐습니다."
    embed = message["embeds"][0]
    assert embed["title"] == "Question title"
    assert embed["description"] == "question body @everyone"
    assert embed["url"] == "https://contest.example.test/operator/contests/first/board?questionId=question-1"
    assert {field["name"]: field["value"] for field in embed["fields"]} == {
        "대회": "Contest first", "공개 범위": label, "질문자": "Question Author", "팀": "Question Team",
    }
    assert message["allowed_mentions"] == {"parse": []}
    assert "never-forward@example.test" not in json.dumps(message)


def test_worker_uses_latest_visibility_and_skips_deleted_question(db_sessions, monkeypatch):
    messages = []
    monkeypatch.setattr(discord, "_post", lambda path, payload: (messages.append(payload) or 200, None))
    discord.add_settings("first", name="First destination", webhook_url=FIRST_URL)
    with db_sessions.begin() as db:
        question(db, "kept")
        question(db, "removed")
    with db_sessions.begin() as db:
        db.execute(update(ContestQuestionRow).where(ContestQuestionRow.contest_question_id == "kept").values(visibility="private"))
        db.execute(delete(ContestQuestionRow).where(ContestQuestionRow.contest_question_id == "removed"))
    while discord.process_next():
        pass
    assert len(messages) == 1
    assert {field["value"] for field in messages[0]["embeds"][0]["fields"]} >= {"비공개"}


def test_rotation_preserves_idempotent_resave_and_cancels_old_destination(db_sessions):
    first = discord.add_settings("first", name="First destination", webhook_url=FIRST_URL)["webhook_id"]
    second = discord.add_settings("first", name="Second destination", webhook_url=SECOND_URL)["webhook_id"]
    with db_sessions.begin() as db:
        question(db, "before-rotation")
    renamed = discord.update_settings("first", first, name="Renamed", webhook_url=None)
    assert renamed == {"webhook_id": first, "name": "Renamed"}
    discord.update_settings("first", first, name="Renamed", webhook_url=FIRST_URL.replace("/api/", "/api/v10/"))
    with db_sessions() as db:
        assert db.get(Delivery, ("before-rotation", first))
        assert db.get(Delivery, ("before-rotation", second))
    discord.update_settings("first", first, name="Renamed", webhook_url=THIRD_URL)
    with db_sessions() as db:
        assert db.get(Delivery, ("before-rotation", first)) is None
        assert db.get(Delivery, ("before-rotation", second))
    with db_sessions.begin() as db:
        question(db, "after-rotation")
    discord.delete_settings("first", first)
    with db_sessions() as db:
        assert db.get(Delivery, ("after-rotation", first)) is None
        assert db.get(Delivery, ("after-rotation", second))


def test_unconfigured_and_rolled_back_questions_do_not_queue(db_sessions):
    with db_sessions.begin() as db:
        question(db, "unconfigured")
    discord.add_settings("first", name="First destination", webhook_url=FIRST_URL)
    with db_sessions() as db:
        question(db, "discarded")
        db.rollback()
    assert not discord.process_next()
    with db_sessions() as db:
        assert db.scalar(select(Delivery.contest_question_id)) is None


def test_rate_limit_pauses_only_that_webhook_including_new_questions(db_sessions, monkeypatch):
    clock = [now_utc() + timedelta(seconds=1)]
    monkeypatch.setattr(discord, "now_utc", lambda: clock[0])
    sends = []

    def post(path, payload):
        sends.append((path, payload["embeds"][0]["url"]))
        return (429, 20.5) if len(sends) == 1 else (200, None)

    monkeypatch.setattr(discord, "_post", post)
    discord.add_settings("first", name="Rate limited", webhook_url=FIRST_URL)
    with db_sessions.begin() as db:
        question(db, "rate-limited")
    assert discord.process_next()
    discord.add_settings("first", name="Healthy", webhook_url=SECOND_URL)
    with db_sessions.begin() as db:
        question(db, "queued-during-rate-limit")
    assert discord.process_next()
    assert SECOND_TOKEN in sends[1][0]
    assert not discord.process_next()
    clock[0] += timedelta(seconds=21)
    assert discord.process_next() and discord.process_next() and not discord.process_next()
    assert FIRST_TOKEN in sends[2][0] and FIRST_TOKEN in sends[3][0]
    assert any("rate-limited" in link for _, link in sends[2:])


def test_discord_request_uses_fixed_tls_and_does_not_follow_redirects(monkeypatch):
    calls = []

    class Connection:
        def __init__(self, host, timeout):
            calls.append((host, timeout))

        def request(self, method, path, body, headers):
            calls.append((method, path, json.loads(body), headers["Content-Type"]))

        def getresponse(self):
            return type("Redirect", (), {"status": 302})()

        def close(self):
            calls.append("closed")

    monkeypatch.setattr(discord.http.client, "HTTPSConnection", Connection)
    path = discord._webhook_path(FIRST_URL)
    payload = {"content": "Test", "allowed_mentions": {"parse": []}}
    assert discord._post(path, payload) == (302, None)
    assert calls == [("discord.com", 5), ("POST", path + "?wait=true", payload, "application/json"), "closed"]


def test_confirmed_gone_endpoint_disconnects_without_sending_more(db_sessions, monkeypatch, caplog):
    requests = []
    def send(path, _):
        requests.append(path)
        return (404 if FIRST_TOKEN in path else 200), None

    monkeypatch.setattr(discord, "_post", send)
    discord.add_settings("first", name="Gone", webhook_url=FIRST_URL)
    healthy = discord.add_settings("first", name="Healthy", webhook_url=SECOND_URL)
    with db_sessions.begin() as db:
        question(db, "original")
        question(db, "still-pending")
    while discord.process_next():
        pass
    assert discord.list_settings("first") == [healthy]
    assert FIRST_TOKEN not in caplog.text
    with db_sessions.begin() as db:
        question(db, "after-disconnection")
    assert discord.process_next() and not discord.process_next()
    assert sum(FIRST_TOKEN in path for path in requests) == 1
    assert sum(SECOND_TOKEN in path for path in requests) == 3


def test_confirmed_gone_response_keeps_replacement_config(db_sessions, monkeypatch):
    first = discord.add_settings("first", name="First destination", webhook_url=FIRST_URL)

    def post(*_):
        discord.update_settings("first", first["webhook_id"], name=first["name"], webhook_url=SECOND_URL)
        return 404, None

    monkeypatch.setattr(discord, "_post", post)
    with db_sessions.begin() as db:
        question(db, "old-destination")
    assert discord.process_next()
    assert discord.list_settings("first") == [first]


def test_rate_limit_delay_uses_header_or_small_discord_json():
    response = SimpleNamespace(getheader=lambda _: "18.5", read=lambda _: pytest.fail("expected the header"))
    assert discord._retry_after(response) == 18.5
    response = SimpleNamespace(getheader=lambda _: None, read=lambda size: b'{"retry_after": 2.25}' if size == 4096 else b'')
    assert discord._retry_after(response) == 2.25


def test_unicode_and_escaped_question_stay_inside_discord_embed_budget():
    contest_title = "🎉" * 253 + "**"
    payload = discord._message("first", "question", contest_title, "**line**", "🎉" * 5000,
        "Author", "Team", public=False)
    assert payload["content"].splitlines()[0] == "대회 · " + "🎉" * 253 + r"\*\*"
    embed = payload["embeds"][0]
    assert embed["title"] == r"\*\*line\*\*"
    assert embed["description"].endswith("…")
    assert len(embed["description"].encode("utf-16-le")) <= 2 * 4096
