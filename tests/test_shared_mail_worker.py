import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.orm_models import MailQueueItemRow
from app.services import sso_client
from app.services import store as store_module
from app.services.store import store
from app.settings import settings
from app.workers import mail_worker


@pytest.fixture
def clock(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'mail.db'}")
    MailQueueItemRow.__table__.create(engine)
    monkeypatch.setattr(store, "_session", sessionmaker(bind=engine))
    monkeypatch.setattr(settings, "mail_worker_batch_size", 1)
    monkeypatch.setattr(settings, "sso_api_url", "https://sso.test/api")
    monkeypatch.setattr(settings, "sso_client_secret", SecretStr("contest-secret" * 4))
    current = [datetime(2026, 11, 29, tzinfo=timezone.utc)]
    monkeypatch.setattr(store_module, "now_utc", lambda: current[0])
    monkeypatch.setattr(mail_worker, "now_utc", lambda: current[0])
    yield current
    engine.dispose()


def enqueue(label):
    return store.enqueue_mail("contest_notice_created", "recipient@example.com", label, "plain", "<p>html</p>")


def persisted(delivery_id):
    with store._session() as db:
        return db.get(MailQueueItemRow, delivery_id)


def response(delivery_id, status, *, code=200, sent_at=None):
    return httpx.Response(code, json={"data": {
        "delivery_id": delivery_id, "status": status, "sent_at": sent_at,
    }})


def missing():
    return httpx.Response(404, json={"error": {"code": "mail_not_found"}})


def upstream(monkeypatch, handler):
    def authenticated(request):
        assert request.url.host == "sso.test"
        assert request.headers["authorization"] == "Bearer " + "contest-secret" * 4
        assert request.method == "POST"
        return handler(request)
    client = httpx.Client(transport=httpx.MockTransport(authenticated))
    monkeypatch.setattr(sso_client, "_http", lambda: client)


def test_handoff_reconciles_after_timeout_and_preserves_unrelated_legacy_status(clock, monkeypatch):
    legacy = enqueue("Legacy already in flight")
    store.mark_mail_status(legacy.mail_queue_id, "sending")
    first = enqueue("First")
    second = enqueue("Second")
    sent_at = int((clock[0] + timedelta(seconds=14)).timestamp())
    posted = []
    polled = []

    def sso(request):
        payload = json.loads(request.content)
        if request.url.path.endswith("/mail"):
            posted.append(payload["delivery_id"])
            assert payload["recipient"] == "recipient@example.com"
            assert payload["subject"] in ("First", "Second")
            assert payload["body_text"] == "plain"
            assert payload["body_html"] == "<p>html</p>"
            if payload["delivery_id"] == first.mail_queue_id:
                raise httpx.ReadTimeout("outbox insert committed before timeout")
            return response(second.mail_queue_id, "queued", code=202)
        delivery_id = request.url.path.rsplit("/", 1)[-1]
        polled.append(delivery_id)
        return response(delivery_id, "sent", sent_at=sent_at)

    upstream(monkeypatch, sso)
    mail_worker.deliver_shared_mail()
    assert persisted(first.mail_queue_id).status == "sending"
    clock[0] += timedelta(seconds=16)
    mail_worker.deliver_shared_mail()
    assert polled == [first.mail_queue_id]
    assert posted == [first.mail_queue_id, second.mail_queue_id]
    first = persisted(first.mail_queue_id)
    assert first.status == "sent"
    assert first.sent_at.replace(tzinfo=timezone.utc).timestamp() == sent_at
    assert persisted(second.mail_queue_id).status == "sending"
    assert persisted(legacy.mail_queue_id).status == "sending"


@pytest.mark.parametrize("accepted,wait", [(False, timedelta(seconds=16)),
                                         (True, timedelta(seconds=16)),
                                         (False, timedelta(hours=25))])
def test_missing_receipt_retries_only_a_recent_uncertain_enqueue(clock, monkeypatch, accepted, wait):
    item = enqueue("Missing receipt")
    item_id = item.mail_queue_id
    requests = []

    def sso(request):
        requests.append(request.url.path)
        if request.url.path.endswith("/mail"):
            assert json.loads(request.content)["delivery_id"] == item_id
            if len(requests) == 1 and not accepted:
                raise httpx.ReadTimeout("not committed")
            return response(item_id, "queued", code=202)
        return missing()

    upstream(monkeypatch, sso)
    mail_worker.deliver_shared_mail()
    assert persisted(item_id).shared_delivery_accepted is accepted
    clock[0] += wait
    mail_worker.deliver_shared_mail()
    assert requests[:2] == ["/api/services/contest/mail", f"/api/services/contest/mail/{item_id}"]
    if accepted or wait >= mail_worker.COMMON_MAIL_UNCERTAIN_WINDOW:
        assert len(requests) == 2
        assert persisted(item_id).status == "failed"
    else:
        assert requests[2:] == ["/api/services/contest/mail"]
        assert persisted(item_id).shared_delivery_accepted is True


def test_cancel_during_handoff_is_reconciled_with_common_queue(clock, monkeypatch):
    item_id = enqueue("Cancel before sending").mail_queue_id
    requests = []

    def sso(request):
        requests.append(request.url.path)
        if request.url.path.endswith("/mail"):
            store.mark_mail_status(item_id, "canceled")
            return response(item_id, "queued", code=202)
        return response(item_id, "canceled")

    upstream(monkeypatch, sso)
    mail_worker.deliver_shared_mail()
    clock[0] += timedelta(seconds=3)
    mail_worker.deliver_shared_mail()
    assert requests == ["/api/services/contest/mail", f"/api/services/contest/mail/{item_id}/cancel"]
    item = persisted(item_id)
    assert item.status == "canceled"
    assert item.shared_delivery_check_at is None
