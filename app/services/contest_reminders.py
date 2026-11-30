from datetime import datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.orm_models import MailQueueItemRow


REMINDER_WINDOWS = (
    ("24h", timedelta(hours=24), "24시간", "대회 일정, 문제 공개 설정, 운영진 역할을 확인해 주세요."),
    ("1h", timedelta(hours=1), "1시간", "참가팀 접속 상태와 채점 환경을 확인하고 필요한 공지를 올려 주세요."),
    ("10m", timedelta(minutes=10), "10분", "운영 화면을 열어 문제 공개와 스코어보드 설정을 최종 확인해 주세요."),
)
OPERATOR_REMINDER_TYPES = tuple(f"contest_operator_reminder_{code}" for code, *_ in REMINDER_WINDOWS)


def previous_invitation_times(db: Session, contest_id: str) -> dict[tuple[str, str], datetime]:
    # Historical rows have no individual invitation timestamp. A scoped mail
    # record can confirm one. A team's creation time cannot identify when a
    # member was added or an address was replaced.
    mail = MailQueueItemRow
    email = func.lower(mail.recipient_email)
    return {
        (mail_type, recipient): queued_at
        for mail_type, recipient, queued_at in db.execute(
            select(mail.mail_type, email, func.max(mail.created_at))
            .where(mail.contest_id == contest_id, mail.mail_type.in_(("participant_invited", "contest_operator_assigned")))
            .group_by(mail.mail_type, email)
        )
    }


def cancel_operator_reminders(db: Session, email: str, contest_id: str | None = None) -> None:
    mail = MailQueueItemRow
    fields = [
        func.lower(mail.recipient_email) == email.strip().lower(),
        mail.mail_type.in_(OPERATOR_REMINDER_TYPES),
        (mail.status == "pending") | ((mail.status == "sending") & mail.shared_delivery_check_at.is_not(None)),
    ]
    if contest_id is not None:
        fields.append(mail.contest_id == contest_id)
    db.execute(update(mail).where(*fields).values(status="canceled"))
