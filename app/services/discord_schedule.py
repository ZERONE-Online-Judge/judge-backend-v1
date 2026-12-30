"""Deliver Discord confirmations and contest schedule announcements."""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models import ContestStatus, ScoreboardFreezeMode, new_id, now_utc
from app.orm_models import (
    ContestDiscordEventRow as Event,
    ContestDiscordWebhookRow as Webhook,
    ContestRow,
)
from app.presentation_alerts import default_alert_minutes
from app.services import discord_webhooks as discord
from app.services.mail_templates import absolute_url


logger = logging.getLogger(__name__)
ACTIVE_STATUSES = (ContestStatus.SCHEDULED, ContestStatus.OPEN, ContestStatus.RUNNING)
FINISHED_STATUSES = (ContestStatus.ENDED, ContestStatus.FINALIZED, ContestStatus.ARCHIVED)
CONNECTION = "connection"
# Stage just before the deadline so reading the scoreboard can advance an
# active contest to "ended" at the deadline without consuming its end alert.
SCHEDULE_WINDOW = timedelta(seconds=5)
TIMING_LIFETIME = timedelta(seconds=30)
# A stopped worker must leave time for another claim before the alert expires.
TIMING_LEASE = timedelta(seconds=20)
CONNECTION_LIFETIME = timedelta(days=1)
EVENT_RETENTION = timedelta(days=1)
MAX_WARNING_OFFSET = timedelta(days=7)
START_WARNINGS = (
    (timedelta(hours=1), "1시간"),
    (timedelta(minutes=30), "30분"),
    (timedelta(minutes=10), "10분"),
)


@dataclass(frozen=True)
class Claim:
    webhook_id: str
    generation: str
    event_key: str
    lease_id: str
    attempts: int
    expires_at: datetime

    def owned(self):
        return (
            Event.webhook_id == self.webhook_id,
            Event.webhook_generation == self.generation,
            Event.event_key == self.event_key,
            Event.lease_id == self.lease_id,
        )


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _clock_time(value: datetime) -> datetime:
    value = _utc(value)
    return value.replace(microsecond=(value.microsecond // 1000) * 1000)


def _timings(contest: ContestRow) -> dict[datetime, list[str]]:
    start_at = _clock_time(contest.start_at)
    end_at = _clock_time(contest.end_at)
    if end_at <= start_at:
        return {}
    timings = {
        start_at: ["대회가 시작되었습니다."],
        end_at: ["대회가 종료되었습니다."],
    }
    for offset, label in START_WARNINGS:
        timings[start_at - offset] = [f"대회 시작 {label} 전입니다."]
    freeze_at = _clock_time(contest.freeze_at) if contest.freeze_at else None
    freeze_mode = contest.scoreboard_freeze_mode or ScoreboardFreezeMode.AUTO
    if freeze_mode == ScoreboardFreezeMode.AUTO and freeze_at is not None and start_at < freeze_at < end_at:
        timings[freeze_at] = ["스코어보드가 프리즈되었습니다."]
        freeze_minutes = contest.presentation_freeze_alert_minutes
        for minute in default_alert_minutes() if freeze_minutes is None else freeze_minutes:
            due = freeze_at - timedelta(minutes=minute)
            timings.setdefault(due, []).append(f"스코어보드 프리즈 {minute}분 전입니다.")
    end_minutes = contest.presentation_end_alert_minutes
    for minute in default_alert_minutes() if end_minutes is None else end_minutes:
        due = end_at - timedelta(minutes=minute)
        timings.setdefault(due, []).append(f"제출 마감 {minute}분 전입니다.")
    return timings


def _event_values(webhook: Webhook, key: str, *, now: datetime, due: datetime, lifetime: timedelta) -> dict:
    return {
        "webhook_id": webhook.webhook_id,
        "webhook_generation": webhook.generation,
        "event_key": key,
        "due_at": due,
        "created_at": now,
        "expires_at": due + lifetime,
        "next_attempt_at": due,
        "attempts": 0,
    }


def delete_settings_events(db: Session, webhook_ids: list[str]) -> None:
    db.execute(delete(Event).where(Event.webhook_id.in_(webhook_ids)))


def enqueue_connection(db: Session, webhook: Webhook) -> None:
    now = now_utc()
    webhook.alerts_enabled_at = now
    db.flush()
    db.execute(delete(Event).where(Event.webhook_id == webhook.webhook_id, Event.webhook_generation != webhook.generation))
    db.add(Event(**_event_values(webhook, CONNECTION, now=now, due=now, lifetime=CONNECTION_LIFETIME)))


def _stage_nearby_events(db: Session, now: datetime) -> None:
    earliest, latest = now - SCHEDULE_WINDOW, now + SCHEDULE_WINDOW
    hook_exists = select(Webhook.webhook_id).where(Webhook.contest_id == ContestRow.contest_id).exists()
    contests = db.scalars(select(ContestRow).where(
        ContestRow.deleted_at.is_(None),
        ContestRow.status.in_(ACTIVE_STATUSES),
        ContestRow.end_at >= earliest,
        ContestRow.start_at <= latest + MAX_WARNING_OFFSET,
        hook_exists,
    ))
    for contest in contests:
        dues = [due for due in _timings(contest) if earliest < due <= latest]
        if not dues:
            continue
        webhooks = db.scalars(select(Webhook).where(Webhook.contest_id == contest.contest_id)
            .order_by(Webhook.webhook_id).with_for_update(read=True, key_share=True))
        values = [
            _event_values(webhook, f"timing:{due.isoformat()}", now=now, due=due, lifetime=TIMING_LIFETIME)
            for webhook in webhooks for due in dues
            if webhook.alerts_enabled_at is not None and _utc(webhook.alerts_enabled_at) <= due
        ]
        if values:
            insert = postgres_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
            db.execute(insert(Event).values(values).on_conflict_do_nothing(
                index_elements=(Event.webhook_id, Event.webhook_generation, Event.event_key),
            ))


def stage_due() -> None:
    now = now_utc()
    with SessionLocal() as db:
        _stage_nearby_events(db, now)
        db.execute(delete(Event).where(Event.expires_at < now - EVENT_RETENTION))
        db.commit()


def _claim() -> Claim | None:
    now = now_utc()
    with SessionLocal() as db:
        event = db.scalar(select(Event).join(Webhook, and_(
            Webhook.webhook_id == Event.webhook_id,
            Webhook.generation == Event.webhook_generation,
        )).where(
            Event.next_attempt_at <= now,
            Event.expires_at > now,
            or_(Webhook.retry_not_before.is_(None), Webhook.retry_not_before <= now),
        ).order_by(Event.due_at, Event.webhook_id, Event.event_key).limit(1)
          .with_for_update(of=Event, skip_locked=True))
        if event is None:
            db.commit()
            return None
        lease_id = new_id()
        claim = Claim(event.webhook_id, event.webhook_generation, event.event_key, lease_id,
                      event.attempts + 1, _utc(event.expires_at))
        lease_duration = timedelta(seconds=discord.LEASE_SECONDS) if event.event_key == CONNECTION else TIMING_LEASE
        reserved = db.execute(update(Event).where(
            Event.webhook_id == event.webhook_id,
            Event.webhook_generation == event.webhook_generation,
            Event.event_key == event.event_key,
            Event.next_attempt_at <= now,
        ).values(
            attempts=claim.attempts,
            lease_id=lease_id,
            next_attempt_at=now + lease_duration,
        ).execution_options(synchronize_session=False))
        db.commit()
        return claim if reserved.rowcount == 1 else None


def _timing_description(contest: ContestRow, event: Event) -> str | None:
    due = _utc(event.due_at)
    if contest.status in ACTIVE_STATUSES:
        lines = _timings(contest).get(due)
        return "\n".join(lines) if lines else None
    if (contest.status in FINISHED_STATUSES and due == _clock_time(contest.end_at)
            and _utc(event.created_at) < due):
        # Other scheduled announcements become obsolete when a contest closes early.
        return "대회가 종료되었습니다."
    return None


def _load_delivery(claim: Claim) -> tuple[str, dict] | None:
    with SessionLocal() as db:
        row = db.execute(select(Event, Webhook, ContestRow).join(Webhook, and_(
            Webhook.webhook_id == Event.webhook_id,
            Webhook.generation == Event.webhook_generation,
        )).join(ContestRow, ContestRow.contest_id == Webhook.contest_id).where(
            *claim.owned(), Event.expires_at > now_utc(), ContestRow.deleted_at.is_(None),
        )).one_or_none()
        if row is None:
            return None
        event, webhook, contest = row
        path = discord._stored_path(webhook.encrypted_url)
        if path is None:
            return None
        contest_path = f"/operator/contests/{quote(contest.contest_id, safe='')}"
        if event.event_key == CONNECTION:
            prefix = "Discord 웹훅 연결 · "
            title = prefix + discord._plain_text(contest.title, 256 - len(prefix))
            description = "이 채널에서 대회 일정과 게시판 질문 알림을 받을 수 있습니다."
            href = f"{contest_path}/board"
        else:
            if contest.status in ("scheduled", "open"):
                from app.services.contest_certification import can_launch
                if not can_launch(db, contest):
                    return None
            title = discord._plain_text(contest.title, 256)
            description = _timing_description(contest, event)
            if description is None:
                return None
            href = f"{contest_path}/scoreboard"
        return path, discord.alert_message(contest.title, embed={
            "title": title, "description": description, "url": absolute_url(href),
        })


def process_next() -> bool:
    claim = _claim()
    if claim is None:
        return False
    delivery = _load_delivery(claim) if claim.attempts <= discord.MAX_ATTEMPTS else None
    status, retry_after = discord._post(*delivery) if delivery is not None else (None, None)
    retryable = status is not None and (status in {0, 429} or 500 <= status < 600)
    delay = max(1, retry_after) if retry_after is not None else 5 * 2 ** (claim.attempts - 1)
    retry_at = now_utc() + timedelta(seconds=delay)
    with SessionLocal() as db:
        if status == 404:
            endpoint = db.get(Webhook, claim.webhook_id, with_for_update=True)
            if endpoint is not None and endpoint.generation == claim.generation:
                discord._delete_webhooks(db, [claim.webhook_id])
        if status == 429:
            discord._delay_endpoint(db, claim.webhook_id, claim.generation, retry_at)
        if not (retryable and claim.attempts < discord.MAX_ATTEMPTS and retry_at < claim.expires_at):
            retry_at = None
            if status is not None and not 200 <= status < 300:
                logger.warning("Discarding Discord contest alert for webhook %s (HTTP %s)",
                               claim.webhook_id, status or "unreachable")
        db.execute(update(Event).where(*claim.owned()).values(next_attempt_at=retry_at, lease_id=None))
        db.commit()
    return True
