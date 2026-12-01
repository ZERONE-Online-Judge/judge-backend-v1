"""Exercise the operator and participant entry points for Discord alerts."""
import json
from uuid import uuid4

from sqlalchemy import select

from app.database import SessionLocal
from app.orm_models import ContestDiscordEventRow, OperationalAuditLogRow
from app.services import discord_webhooks
from app.services.store import store
from test_board_policy import client, context, login, post, visibility_context  # noqa: F401


WEBHOOK = "https://discord.com/api/webhooks/123456789012345678/" + "sandbox-token_" * 5
SECOND_WEBHOOK = WEBHOOK.replace("123456789012345678", "234567890123456789")


def endpoint(c):
    return f"/api/operator/contests/{c['cid']}/board/discord-webhooks"


def operator(c, role):
    email = f"discord-{uuid4().hex}@zoj.com"
    store.upsert_contest_operator(c["cid"], email, role, [role])
    return login(email)


def add_webhook(url, auth, name, webhook_url):
    return client.post(url, headers=auth, json={"name": name, "webhook_url": webhook_url})


def test_connection_confirmation_follows_webhook_changes(context):
    url = endpoint(context)
    owner = context["owner"]
    response = add_webhook(url, owner, "운영진", WEBHOOK)
    assert response.status_code == 200, response.text
    webhook_id = response.json()["data"]["webhook_id"]
    item_url = f"{url}/{webhook_id}"

    def connection_events():
        with SessionLocal() as db:
            return db.execute(select(
                ContestDiscordEventRow.event_key,
                ContestDiscordEventRow.webhook_generation,
            ).where(ContestDiscordEventRow.webhook_id == webhook_id)).all()

    [(kind, generation)] = connection_events()
    assert kind == "connection"
    assert client.patch(item_url, headers=owner, json={"name": "현장"}).status_code == 200
    assert client.patch(item_url, headers=owner, json={"name": "현장", "webhook_url": WEBHOOK}).status_code == 200
    assert connection_events() == [(kind, generation)]

    changed = client.patch(item_url, headers=owner, json={"name": "현장", "webhook_url": SECOND_WEBHOOK})
    assert changed.status_code == 200, changed.text
    [(new_kind, new_generation)] = connection_events()
    assert new_kind == "connection" and new_generation != generation

    assert client.delete(item_url, headers=owner).status_code == 200
    assert connection_events() == []


def test_only_board_managers_can_manage_webhook_and_audit_omits_secret(context):
    c = context
    url = endpoint(c)
    reader = operator(c, "notices_manager")
    manager = operator(c, "posts_manager")
    read_board = f"/api/operator/contests/{c['cid']}/boards"
    assert client.get(read_board, headers=reader).status_code == 200
    assert client.get(url).status_code == 401
    assert client.get(url, headers=manager).json()["data"] == {"webhooks": []}
    invalid = add_webhook(url, manager, "운영진", WEBHOOK.replace("discord.com", "example.test"))
    assert invalid.status_code == 422
    assert "sandbox-token_" not in invalid.text
    configured = add_webhook(url, manager, "  운영진  ", WEBHOOK)
    assert configured.status_code == 200, configured.text
    destination = configured.json()["data"]
    assert destination == {"webhook_id": destination["webhook_id"], "name": "운영진"}
    assert WEBHOOK not in configured.text
    item_url = url + "/" + destination["webhook_id"]
    for auth in (reader, c["outsider"], c["member"]):
        assert client.get(url, headers=auth).status_code in {401, 403}
        assert add_webhook(url, auth, "Blocked", WEBHOOK).status_code in {401, 403}
        assert client.patch(item_url, headers=auth, json={"name": "Blocked"}).status_code in {401, 403}
        assert client.delete(item_url, headers=auth).status_code in {401, 403}

    duplicate = add_webhook(url, manager, "Duplicate", WEBHOOK)
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "board_discord_webhook_duplicate"
    renamed = client.patch(item_url, headers=manager, json={"name": "채점 문의"})
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["data"] == destination | {"name": "채점 문의"}
    assert client.get(url, headers=c["owner"]).json()["data"] == {"webhooks": [renamed.json()["data"]]}

    other = {"cid": store.create_contest("Another contest", "Organizer", "").contest_id}
    operator(other, "master")
    other_manager = operator(other, "posts_manager")
    other_url = endpoint(other) + "/" + destination["webhook_id"]
    assert client.patch(other_url, headers=other_manager, json={"name": "Blocked"}).status_code == 404
    assert client.delete(other_url, headers=other_manager).status_code == 404
    assert client.delete(item_url, headers=manager).json()["data"] == {"deleted": True}
    assert client.get(url, headers=manager).json()["data"] == {"webhooks": []}

    with SessionLocal() as db:
        audits = db.scalars(select(OperationalAuditLogRow).where(OperationalAuditLogRow.path.in_([url, item_url]))).all()
        assert any(row.status_code == 200 and row.method == "POST" for row in audits)
        assert any(row.status_code == 200 and row.method == "PATCH" for row in audits)
        assert any(row.status_code == 200 and row.method == "DELETE" for row in audits)
        assert all("sandbox-token_" not in row.details and "webhook_url" not in row.details for row in audits)


def test_public_and_private_questions_reach_each_destination_and_delete_is_independent(context, monkeypatch):
    c = context
    url = endpoint(c)
    first = add_webhook(url, c["owner"], "메인 운영진", WEBHOOK)
    second = add_webhook(url, c["owner"], "현장 운영진", SECOND_WEBHOOK)
    assert first.status_code == second.status_code == 200
    first_path, second_path = ["/api/v10" + webhook.removeprefix("https://discord.com/api") for webhook in (WEBHOOK, SECOND_WEBHOOK)]
    public = post(c, title="Question about memory", body="How is memory measured? @everyone").json()["data"]
    private = post(c, title="Secret title", body="Secret body", visibility="private").json()["data"]
    events = {first_path: [], second_path: []}

    def receive(path, message):
        events[path].append(message)
        return 204, None

    monkeypatch.setattr(discord_webhooks, "_post", receive)
    assert all(discord_webhooks.process_next() for _ in range(4))
    assert not discord_webhooks.process_next()

    for messages in events.values():
        assert len(messages) == 2
        assert all(event["allowed_mentions"]["parse"] == [] for event in messages)
        messages = [json.dumps(event, ensure_ascii=False) for event in messages]
        public_message = next(message for message in messages if public["contest_question_id"] in message)
        private_message = next(message for message in messages if private["contest_question_id"] in message)
        assert all(value in public_message for value in ("Question about memory", "How is memory measured?", public["author_name"], public["team_name"]))
        assert all(value in private_message for value in ("Secret title", "Secret body", private["author_name"], private["team_name"], "비공개"))
        assert all(c["email"] not in message for message in messages)

    queued = post(c, title="Only remaining destination").json()["data"]
    first_id = first.json()["data"]["webhook_id"]
    assert client.delete(url + "/" + first_id, headers=c["owner"]).status_code == 200
    assert discord_webhooks.process_next()
    assert not discord_webhooks.process_next()
    assert len(events[first_path]) == 2
    assert len(events[second_path]) == 3
    assert queued["contest_question_id"] in json.dumps(events[second_path][-1])


def test_preview_question_does_not_enter_discord_queue(context, monkeypatch):
    c = context
    calls = []
    monkeypatch.setattr(discord_webhooks, "enqueue_question", lambda *args: calls.append(args))
    preview = client.post(f"/api/auth/general/contests/{c['cid']}/participant-preview-session",
        headers=c["owner"], json={"division_id": c["team"].division_id})
    assert preview.status_code == 200, preview.text
    auth = {"Authorization": "Bearer " + preview.json()["data"]["access_token"]}
    question = post(c | {"member": auth})
    assert question.status_code == 200, question.text
    assert calls == []


def test_webhook_test_uses_only_selected_destination_and_reports_failures(context, monkeypatch):
    c = context
    url = endpoint(c)
    manager = operator(c, "posts_manager")
    reader = operator(c, "notices_manager")
    first = add_webhook(url, manager, "First", WEBHOOK).json()["data"]["webhook_id"]
    second = add_webhook(url, manager, "Second", SECOND_WEBHOOK).json()["data"]["webhook_id"]
    destinations = [url + "/" + key + "/test" for key in (first, second)]
    calls = []

    def receive(path, message):
        calls.append((path, message))
        return (404, None) if "234567890123456789" in path else (200, None)

    monkeypatch.setattr(discord_webhooks, "_post", receive)
    assert client.post(destinations[0], headers=reader).status_code == 403
    assert client.post(destinations[0], headers=c["outsider"]).status_code == 403
    assert calls == []

    sent = client.post(destinations[0], headers=manager)
    assert sent.status_code == 200, sent.text
    assert sent.json()["data"] == {"sent": True}
    assert client.post(destinations[0], headers=manager).status_code == 429
    invalid = client.post(destinations[1], headers=manager)
    assert invalid.status_code == 422, invalid.text
    assert invalid.json()["error"]["code"] == "board_discord_webhook_unavailable"
    assert "sandbox-token_" not in invalid.text
    assert [path for path, _ in calls] == [
        "/api/v10" + value.removeprefix("https://discord.com/api") for value in (WEBHOOK, SECOND_WEBHOOK)
    ]
    assert all(message["allowed_mentions"] == {"parse": []} for _, message in calls)
    assert all(message["content"].splitlines()[0] == f"대회 · {c['contest'].title}" for _, message in calls)
    assert all("알림 테스트" in message["content"] for _, message in calls)
    assert len(client.get(url, headers=manager).json()["data"]["webhooks"]) == 2
