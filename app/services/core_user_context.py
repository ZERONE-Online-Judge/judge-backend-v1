"""Contest-specific context for accounts read by the Core admin service."""

import json

from sqlalchemy import func, select

from app.database import SessionLocal
from app.orm_models import AccessLogRow, ContestRow, OperationalAuditLogRow, StaffAccountRow, TeamMemberRow
from app.services.admin_users import _members, user_detail
from app.services.store import _aware


def user_summaries(emails: list[str]):
    users = {email: {"participant_contest_count": 0, "operator_contest_count": 0,
                     "last_activity_at": None} for email in emails}
    member_email = func.lower(TeamMemberRow.email)
    memberships = _members().with_only_columns(
        member_email, func.count(func.distinct(ContestRow.contest_id)), func.max(TeamMemberRow.last_login_at),
        maintain_column_froms=True,
    ).where(member_email.in_(emails)).group_by(member_email)
    staff_email = func.lower(StaffAccountRow.email)
    with SessionLocal() as db:
        for email, count, last_login in db.execute(memberships):
            users[email].update(participant_contest_count=count, last_activity_at=_aware(last_login))

        assignments = {email: {contest for contest, permissions in json.loads(raw or "{}").items() if permissions}
                       for email, raw in db.execute(select(staff_email, StaffAccountRow.contest_scopes)
                                                    .where(staff_email.in_(emails)))}
        assigned = set().union(*assignments.values())
        if assigned:
            available = set(db.scalars(select(ContestRow.contest_id)
                                       .where(ContestRow.contest_id.in_(assigned), ContestRow.deleted_at.is_(None))))
            for email, contests in assignments.items():
                users[email]["operator_contest_count"] = len(contests & available)

        for address, occurred in ((AccessLogRow.email, AccessLogRow.created_at),
                                  (OperationalAuditLogRow.actor_email, OperationalAuditLogRow.created_at)):
            matches = select(address, func.max(occurred)).where(address.in_(emails)).group_by(address)
            for email, recent in db.execute(matches):
                previous = users[email]["last_activity_at"]
                moment = _aware(recent)
                if previous is None or moment > previous:
                    users[email]["last_activity_at"] = moment
    return users


def contest_context(email: str):
    summary = user_detail(email, require_roster=False)
    with SessionLocal() as db:
        access = db.execute(select(AccessLogRow.access_log_id, AccessLogRow.event_type,
                                   AccessLogRow.created_at, AccessLogRow.contest_title)
                            .where(AccessLogRow.email == email)
                            .order_by(AccessLogRow.created_at.desc(), AccessLogRow.access_log_id.desc()).limit(25))
        events = [{"id": ident, "kind": "access", "action": event, "occurred_at": _aware(at), "context": contest}
                  for ident, event, at, contest in access]
        operations = db.execute(select(OperationalAuditLogRow.operational_audit_log_id, OperationalAuditLogRow.action,
                                       OperationalAuditLogRow.created_at, ContestRow.title)
                                .outerjoin(ContestRow, OperationalAuditLogRow.contest_id == ContestRow.contest_id)
                                .where(OperationalAuditLogRow.actor_email == email)
                                .order_by(OperationalAuditLogRow.created_at.desc(),
                                          OperationalAuditLogRow.operational_audit_log_id.desc()).limit(25))
        events.extend({"id": ident, "kind": "operation", "action": event, "occurred_at": _aware(at), "context": contest}
                      for ident, event, at, contest in operations)
    return {"participations": summary["participations"], "operator_contests": summary["operator_contests"],
            "activity": events}
