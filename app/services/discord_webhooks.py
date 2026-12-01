"""Contest question delivery through configured Discord incoming webhooks."""

import base64
import hmac
import http.client
import json
import logging
import math
import re
from datetime import datetime, timedelta
from urllib.parse import quote, urlencode

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models import new_id, now_utc
from app.orm_models import (
    ContestDiscordDeliveryRow as Delivery,
    ContestDiscordWebhookRow as Webhook,
    ContestQuestionRow,
    ContestRow,
    ParticipantTeamRow,
    TeamMemberRow,
)
from app.services.errors import AppError, not_found
from app.services.mail_templates import absolute_url
from app.settings import settings


logger = logging.getLogger(__name__)
DISCORD_HOST = "discord.com"
WEBHOOK_URL = re.compile(
    r"https://discord\.com/api(?:/v10)?/webhooks/([0-9]{17,20})/([A-Za-z0-9_-]{20,128})"
)
MAX_ATTEMPTS = 5
MAX_WEBHOOKS = 10
MAX_WEBHOOK_NAME = 80
LEASE_SECONDS = 60
REQUEST_TIMEOUT_SECONDS = 5
TEST_INTERVAL_SECONDS = 10


def _webhook_path(url: str) -> str | None:
    match = WEBHOOK_URL.fullmatch(url)
    return f"/api/v10/webhooks/{match[1]}/{match[2]}" if match else None


def _cipher() -> Fernet:
    key = hmac.digest(settings.auth_token_secret.encode(), b"zoj:discord-webhook:v1", "sha256")
    return Fernet(base64.urlsafe_b64encode(key))


def _require_contest(db: Session, contest_id: str, *, lock: bool = False) -> str:
    statement = select(ContestRow.title).where(ContestRow.contest_id == contest_id)
    if lock:
        statement = statement.with_for_update()
    title = db.scalar(statement)
    if title is None:
        raise not_found()
    return title


def _prepare_endpoint(webhook_url: str) -> tuple[bytes, str]:
    path = _webhook_path(webhook_url.strip())
    if path is None:
        raise AppError(422, "board_discord_webhook_invalid", "Discord 채널에서 복사한 HTTPS 웹훅 URL을 입력해 주세요.")
    endpoint = path.rsplit("/", 2)[1]
    fingerprint = hmac.digest(settings.auth_token_secret.encode(),
        f"zoj:discord-webhook-endpoint:v1:{endpoint}".encode("ascii"), "sha256").hex()
    return path.encode("ascii"), fingerprint


def _webhook_name(name: str) -> str:
    name = name.strip()
    if not 1 <= len(name) <= MAX_WEBHOOK_NAME:
        raise AppError(422, "board_discord_webhook_name_invalid", "웹훅 이름을 1~80자로 입력해 주세요.")
    return name


def _public_settings(row: Webhook) -> dict[str, str]:
    return {"webhook_id": row.webhook_id, "name": row.name}


def list_settings(contest_id: str) -> list[dict[str, str]]:
    with SessionLocal() as db:
        _require_contest(db, contest_id)
        rows = db.scalars(select(Webhook).where(Webhook.contest_id == contest_id)
            .order_by(Webhook.created_at, Webhook.webhook_id))
        return [_public_settings(row) for row in rows]


def _require_unique_endpoint(db: Session, contest_id: str, fingerprint: str) -> None:
    if db.scalar(select(Webhook.webhook_id).where(Webhook.contest_id == contest_id,
            Webhook.endpoint_fingerprint == fingerprint)) is not None:
        raise AppError(409, "board_discord_webhook_duplicate", "이 대회에 이미 등록된 Discord 웹훅입니다.")


def _require_webhook(db: Session, contest_id: str, webhook_id: str) -> Webhook:
    row = db.scalar(select(Webhook).where(Webhook.contest_id == contest_id,
        Webhook.webhook_id == webhook_id).with_for_update())
    if row is None:
        raise not_found()
    return row


def add_settings(contest_id: str, *, name: str, webhook_url: str) -> dict[str, str]:
    from app.services.discord_schedule import enqueue_connection

    name = _webhook_name(name)
    path, fingerprint = _prepare_endpoint(webhook_url)
    with SessionLocal() as db:
        _require_contest(db, contest_id, lock=True)
        _require_unique_endpoint(db, contest_id, fingerprint)
        count = db.scalar(select(func.count()).select_from(Webhook).where(Webhook.contest_id == contest_id))
        if count >= MAX_WEBHOOKS:
            raise AppError(409, "board_discord_webhook_limit", f"대회당 Discord 웹훅을 최대 {MAX_WEBHOOKS}개 등록할 수 있습니다.")
        row = Webhook(contest_id=contest_id, name=name, encrypted_url=_cipher().encrypt(path).decode("ascii"),
                      endpoint_fingerprint=fingerprint)
        db.add(row)
        db.flush()
        enqueue_connection(db, row)
        result = _public_settings(row)
        db.commit()
    return result


def _rotate_endpoint(db: Session, row: Webhook, *, path: bytes, fingerprint: str) -> None:
    from app.services.discord_schedule import enqueue_connection

    cipher = _cipher()
    try:
        if hmac.compare_digest(cipher.decrypt(row.encrypted_url.encode("ascii")), path):
            return
    except (InvalidToken, UnicodeError):
        pass  # A rotated service key must not block replacing the old URL.
    if fingerprint != row.endpoint_fingerprint:
        _require_unique_endpoint(db, row.contest_id, fingerprint)
    # A new channel may have different viewers. Discard only its old pending notices.
    db.execute(delete(Delivery).where(Delivery.webhook_id == row.webhook_id))
    row.encrypted_url = cipher.encrypt(path).decode("ascii")
    row.endpoint_fingerprint = fingerprint
    row.generation = new_id()
    row.retry_not_before = None
    row.test_not_before = None
    enqueue_connection(db, row)


def update_settings(contest_id: str, webhook_id: str, *, name: str, webhook_url: str | None) -> dict[str, str]:
    name = _webhook_name(name)
    with SessionLocal() as db:
        _require_contest(db, contest_id, lock=True)
        row = _require_webhook(db, contest_id, webhook_id)
        if webhook_url is not None:
            path, fingerprint = _prepare_endpoint(webhook_url)
            _rotate_endpoint(db, row, path=path, fingerprint=fingerprint)
        row.name = name
        result = _public_settings(row)
        db.commit()
    return result


def _delete_webhooks(db: Session, webhook_ids: list[str]) -> None:
    from app.services.discord_schedule import delete_settings_events

    delete_settings_events(db, webhook_ids)
    db.execute(delete(Delivery).where(Delivery.webhook_id.in_(webhook_ids)))
    db.execute(delete(Webhook).where(Webhook.webhook_id.in_(webhook_ids)))


def clear_settings(db: Session, contest_id: str) -> None:
    # Match the worker's webhook-before-delivery lock order.
    webhook_ids = db.scalars(select(Webhook.webhook_id).where(Webhook.contest_id == contest_id)
        .order_by(Webhook.webhook_id).with_for_update()).all()
    if webhook_ids:
        _delete_webhooks(db, list(webhook_ids))


def delete_settings(contest_id: str, webhook_id: str) -> None:
    with SessionLocal() as db:
        _require_contest(db, contest_id, lock=True)
        _require_webhook(db, contest_id, webhook_id)
        _delete_webhooks(db, [webhook_id])
        db.commit()


def _stored_path(encrypted_url: str) -> str | None:
    try:
        path = _cipher().decrypt(encrypted_url.encode("ascii")).decode("ascii")
    except (InvalidToken, UnicodeError):
        return None
    return path if _webhook_path(f"https://{DISCORD_HOST}{path}") == path else None


def _delay_endpoint(db: Session, webhook_id: str, generation: str, retry_at: datetime) -> None:
    db.execute(update(Webhook).where(Webhook.webhook_id == webhook_id,
        Webhook.generation == generation,
        or_(Webhook.retry_not_before.is_(None), Webhook.retry_not_before < retry_at),
    ).values(retry_not_before=retry_at))


def send_test_message(contest_id: str, webhook_id: str) -> None:
    with SessionLocal() as db:
        contest_title = _require_contest(db, contest_id)
        webhook = _require_webhook(db, contest_id, webhook_id)
        path = _stored_path(webhook.encrypted_url)
        if path is None:
            raise AppError(422, "board_discord_webhook_invalid", "웹훅 URL을 다시 등록해 주세요.")
        now = now_utc()
        reserved = db.execute(update(Webhook).where(Webhook.webhook_id == webhook_id,
            or_(Webhook.test_not_before.is_(None), Webhook.test_not_before <= now),
            or_(Webhook.retry_not_before.is_(None), Webhook.retry_not_before <= now),
        ).values(test_not_before=now + timedelta(seconds=TEST_INTERVAL_SECONDS))
          .execution_options(synchronize_session=False))
        if reserved.rowcount != 1:
            raise AppError(429, "board_discord_webhook_test_wait", "잠시 후 테스트 발송을 다시 시도해 주세요.")
        generation = webhook.generation
        db.commit()

    status, retry_after = _post(path, alert_message(
        contest_title, "**ZOJ Discord 알림 테스트**\n이 채널에서 대회 일정과 게시판 질문 알림을 받을 수 있습니다.",
    ))
    if 200 <= status < 300:
        return
    if status == 429:
        retry_at = now_utc() + timedelta(seconds=max(1, retry_after or TEST_INTERVAL_SECONDS))
        with SessionLocal() as db:
            _delay_endpoint(db, webhook_id, generation, retry_at)
            db.commit()
        raise AppError(429, "board_discord_webhook_rate_limited", "Discord가 발송을 제한했습니다. 잠시 후 다시 시도해 주세요.")
    if status in {401, 403, 404}:
        raise AppError(422, "board_discord_webhook_unavailable", "Discord에서 웹훅을 사용할 수 없습니다. 채널의 웹훅 URL을 확인해 주세요.")
    raise AppError(502, "board_discord_webhook_test_failed", "Discord에 테스트 메시지를 보내지 못했습니다. 잠시 후 다시 시도해 주세요.")


def enqueue_question(db: Session, question: ContestQuestionRow) -> None:
    """Use the question creation transaction, without calling Discord."""
    # Hold the config rows through the insert so a Discord 404 cannot delete one
    # between the read and the database's delivery foreign-key check.
    webhooks = db.execute(select(Webhook.webhook_id, Webhook.generation)
        .where(Webhook.contest_id == question.contest_id).order_by(Webhook.webhook_id)
        .with_for_update(read=True, key_share=True)).all()
    if not webhooks:
        return
    db.flush()
    db.add_all(Delivery(
        contest_question_id=question.contest_question_id,
        webhook_id=webhook_id,
        webhook_generation=generation,
    ) for webhook_id, generation in webhooks)


def _claim() -> tuple[str, str, str, int] | None:
    now = now_utc()
    with SessionLocal() as db:
        candidate = db.execute(select(Delivery.contest_question_id, Delivery.webhook_id, Delivery.attempts)
            .join(Webhook, Webhook.webhook_id == Delivery.webhook_id)
            .where(Delivery.next_attempt_at <= now,
                   or_(Webhook.retry_not_before.is_(None), Webhook.retry_not_before <= now))
            .order_by(Delivery.next_attempt_at, Delivery.contest_question_id, Delivery.webhook_id)
            .limit(1)
            .with_for_update(of=Delivery, skip_locked=True)).first()
        if candidate is None:
            return None
        question_id, webhook_id, attempts = candidate
        lease_id = new_id()
        claimed = db.execute(update(Delivery)
            .where(Delivery.contest_question_id == question_id, Delivery.webhook_id == webhook_id,
                   Delivery.next_attempt_at <= now)
            .values(lease_id=lease_id, attempts=attempts + 1,
                    next_attempt_at=now + timedelta(seconds=LEASE_SECONDS)))
        if claimed.rowcount != 1:
            return None
        db.commit()
        return question_id, webhook_id, lease_id, attempts + 1


def _plain_text(value: str, limit: int) -> str:
    # Escape Discord formatting and keep limits even with supplementary Unicode.
    escaped = re.sub(r"([\\`*_~<>\[\]|])", r"\\\1", value).replace("\x00", "")
    encoded = escaped.encode("utf-16-le")
    if len(encoded) <= limit * 2:
        return escaped
    return encoded[: (limit - 1) * 2].decode("utf-16-le", errors="ignore") + "…"


def alert_message(contest_title: str, content: str = "", *, embed: dict | None = None) -> dict:
    # Put the name in message content so notification previews can display it.
    title = _plain_text(" ".join(contest_title.split()), 512)
    message = {
        "content": f"대회 · {title}\n{content}" if content else f"대회 · {title}",
        "allowed_mentions": {"parse": []},
    }
    if embed is not None:
        message["embeds"] = [embed]
    return message


def _board_link(contest_id: str, question_id: str) -> str:
    query = urlencode({"questionId": question_id})
    return absolute_url(f"/operator/contests/{quote(contest_id, safe='')}/board?{query}")


def _message(contest_id: str, question_id: str, contest_title: str, title: str, body: str,
             author_name: str | None, team_name: str | None, *, public: bool) -> dict:
    fields = [
        {"name": "대회", "value": _plain_text(contest_title, 256), "inline": False},
        {"name": "공개 범위", "value": "전체 공개" if public else "비공개", "inline": True},
    ]
    if author_name:
        fields.append({"name": "질문자", "value": _plain_text(author_name, 256), "inline": True})
    if team_name:
        fields.append({"name": "팀", "value": _plain_text(team_name, 256), "inline": True})
    return alert_message(contest_title, "새 대회 질문이 등록됐습니다.", embed={
        "title": _plain_text(title, 256),
        "description": _plain_text(body, 4096),
        "url": _board_link(contest_id, question_id),
        "fields": fields,
    })


def _load_delivery(question_id: str, webhook_id: str, lease_id: str) -> tuple[str, dict] | None:
    with SessionLocal() as db:
        row = db.execute(select(
            Webhook.contest_id, Webhook.encrypted_url, ContestRow.title,
            ContestQuestionRow.visibility, ContestQuestionRow.title, func.substr(ContestQuestionRow.body, 1, 4097),
            TeamMemberRow.name, ParticipantTeamRow.team_name,
        ).select_from(Delivery)
            .join(Webhook, (Webhook.webhook_id == Delivery.webhook_id) & (Webhook.generation == Delivery.webhook_generation))
            .join(ContestRow, ContestRow.contest_id == Webhook.contest_id)
            .join(ContestQuestionRow, (ContestQuestionRow.contest_question_id == Delivery.contest_question_id)
                  & (ContestQuestionRow.contest_id == Webhook.contest_id))
            .outerjoin(TeamMemberRow, TeamMemberRow.team_member_id == ContestQuestionRow.team_member_id)
            .outerjoin(ParticipantTeamRow, ParticipantTeamRow.participant_team_id == ContestQuestionRow.participant_team_id)
            .where(Delivery.contest_question_id == question_id, Delivery.webhook_id == webhook_id,
                   Delivery.lease_id == lease_id)).first()
    if row is None:
        return None
    contest_id, encrypted, contest_title, visibility, title, body, author, team = row
    path = _stored_path(encrypted)
    if path is None:
        logger.warning("Cannot decode Discord webhook for contest %s", contest_id)
        return None
    return path, _message(contest_id, question_id, contest_title, title, body, author, team,
                          public=visibility == "public")


def _retry_after(response: http.client.HTTPResponse) -> float | None:
    delay = response.getheader("Retry-After")
    try:
        if delay is None:
            body = json.loads(response.read(4096))
            delay = body.get("retry_after") if isinstance(body, dict) else None
        seconds = float(delay)
    except (ValueError, TypeError):
        return None
    return min(seconds, 3600) if math.isfinite(seconds) and seconds > 0 else None


def _post(path: str, message: dict) -> tuple[int, float | None]:
    # Fixed TLS origin. No proxy, redirects, URL-bearing HTTP client logs, or response bodies in logs.
    connection = http.client.HTTPSConnection(DISCORD_HOST, timeout=REQUEST_TIMEOUT_SECONDS)
    try:
        connection.request("POST", f"{path}?wait=true", body=json.dumps(message, ensure_ascii=True).encode("ascii"),
                           headers={"Content-Type": "application/json", "User-Agent": "ZOJ-Contest-Discord/1.0"})
        response = connection.getresponse()
        return response.status, _retry_after(response) if response.status == 429 else None
    except (OSError, http.client.HTTPException):
        return 0, None
    finally:
        connection.close()


def process_next() -> bool:
    claim = _claim()
    if claim is None:
        return False
    question_id, webhook_id, lease_id, attempts = claim
    delivery = _load_delivery(question_id, webhook_id, lease_id) if attempts <= MAX_ATTEMPTS else None
    status, retry_after = _post(*delivery) if delivery is not None else (None, None)
    retryable = status is not None and (status in {0, 429} or 500 <= status < 600)
    owned = (Delivery.contest_question_id == question_id, Delivery.webhook_id == webhook_id,
             Delivery.lease_id == lease_id)
    with SessionLocal() as db:
        delay = max(1, retry_after) if retry_after is not None else 5 * 2 ** (attempts - 1)
        retry_at = now_utc() + timedelta(seconds=delay)
        if status in {404, 429}:
            generation = db.scalar(select(Delivery.webhook_generation).where(*owned))
            if generation is not None:
                if status == 404:
                    row = db.get(Webhook, webhook_id, with_for_update=True)
                    if row is not None and row.generation == generation:
                        _delete_webhooks(db, [webhook_id])
                else:
                    _delay_endpoint(db, webhook_id, generation, retry_at)
        if retryable and attempts < MAX_ATTEMPTS:
            db.execute(update(Delivery).where(*owned).values(
                next_attempt_at=retry_at, lease_id=None,
            ))
        else:
            db.execute(delete(Delivery).where(*owned))
            if status is not None and not 200 <= status < 300:
                logger.warning("Discarding Discord delivery for question %s (HTTP %s)", question_id, status or "unreachable")
        db.commit()
    return True
