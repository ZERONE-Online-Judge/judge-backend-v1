"""Deliver certification changes independently of the organizer's request."""

import json
from datetime import datetime, timedelta
from uuid import NAMESPACE_URL, uuid4, uuid5

from sqlalchemy import delete, exists, select, update
from sqlalchemy.orm import aliased

from app.database import SessionLocal
from app.models import now_utc
from app.orm_models import (
    CertificationEventRow,
    ContestCertificationRow,
    ContestRow,
    StaffAccountRow,
)
from app.services import sso_client

REMINDERS = {"deadline", "overdue", "review"}


def reminder_id(cid, kind, key):
    return str(uuid5(NAMESPACE_URL, f"zoj/contest/{cid}/certification/{kind}/{key}"))


def enqueue(db, contest_id, kind, *, key=None):
    event_id = reminder_id(contest_id, kind, key) if key else str(uuid4())
    if key and db.get(CertificationEventRow, event_id):
        return
    now = now_utc()
    db.add(
        CertificationEventRow(event_id=event_id, contest_id=contest_id, kind=kind, created_at=now, retry_at=now)
    )


def due_reminder(contest, row, current, now):
    from app.services.contest_certification import utc

    if not row or not row.checklist["applied"] or contest.status not in ("open", "scheduled"):
        return None
    start = utc(contest.start_at)
    if start <= now:
        return None
    submitted = row.snapshot.get("submitted_at")
    if submitted and row.snapshot["fingerprint"] != current:
        return ("review", submitted)
    deadline = start - timedelta(days=7)
    if not submitted or datetime.fromisoformat(submitted) > deadline:
        if now > deadline:
            return ("overdue", start.isoformat())
        if now >= deadline - timedelta(days=1):
            return ("deadline", start.isoformat())
    return None


def stage_reminders():
    from app.services.contest_certification import evidence

    now = now_utc()
    with SessionLocal.begin() as db:
        pairs = db.execute(
            select(ContestRow, ContestCertificationRow)
            .join(ContestCertificationRow)
            .where(
                ContestRow.status.in_(("open", "scheduled")),
                ContestRow.start_at > now,
                ContestCertificationRow.checklist["applied"].as_boolean().is_(True),
            )
        ).all()
        submitted = {c.contest_id: c for c, r in pairs if r.snapshot.get("submitted_at")}
        facts = evidence(db, submitted) if submitted else {}
        for contest, row in pairs:
            cid = contest.contest_id
            due = due_reminder(contest, row, facts.get(cid, {}).get("fingerprint"), now)
            if due:
                enqueue(db, cid, due[0], key=due[1])


def deliver_next():
    if not sso_client.enabled():
        return False
    with SessionLocal.begin() as db:
        # Do not let a later decision overtake a temporarily failed send for this contest.
        event = CertificationEventRow
        prior = aliased(event)
        next_event = db.scalar(
            select(event)
            .where(
                event.retry_at <= now_utc(),
                ~exists().where(
                    prior.contest_id == event.contest_id,
                    prior.retry_at.is_not(None),
                    prior.created_at < event.created_at,
                ),
            )
            .order_by(event.created_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if not next_event:
            return False
        cid = next_event.contest_id
        contest = db.get(ContestRow, cid)
        if not contest:
            db.delete(next_event)
            return True
        if next_event.kind in REMINDERS:
            from app.services.contest_certification import evidence

            row = db.get(ContestCertificationRow, cid)
            current = evidence(db, {cid: contest})[cid]["fingerprint"]
            due = due_reminder(contest, row, current, now_utc())
            if not due or next_event.event_id != reminder_id(cid, *due):
                db.delete(next_event)
                return True
        # Resolve current permissions, never send to a former operator or to participants.
        organizers = [
            staff.email.lower()
            for staff in db.execute(
                select(
                    StaffAccountRow.staff_account_id, StaffAccountRow.email, StaffAccountRow.contest_scopes
                ).where(StaffAccountRow.is_service_master.is_(False))
            )
            if staff.staff_account_id == contest.owner_staff_account_id
            or "contest.*" in json.loads(staff.contest_scopes).get(cid, [])
        ]
        payload = {
            "event_id": next_event.event_id,
            "contest_id": cid,
            "kind": next_event.kind,
            "title": contest.title[:512],
            "organizers": organizers,
        }
        next_event.retry_at = now_utc() + timedelta(minutes=1)
    if sso_client.call("certification-event", payload, timeout=5).get("received"):
        with SessionLocal.begin() as db:
            match = event.event_id == payload["event_id"]
            if payload["kind"] in REMINDERS:
                # Keep a small per-deadline marker so polling cannot resend the same reminder.
                db.execute(update(event).where(match).values(retry_at=None))
            else:
                db.execute(delete(event).where(match))
    return True
