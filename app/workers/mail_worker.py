import asyncio
import base64
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
import smtplib

try:
    import resend
except ImportError:  # pragma: no cover - production image installs requirements.
    resend = None

from app.settings import settings
from app.models import MailQueueItem, now_utc
from app.services import sso_client
from app.services.errors import AppError
from app.services.store import is_internal_mail_recipient, store

LOGO_PATH = Path(__file__).resolve().parents[1] / "assets" / "logos" / "wordmark-logo.png"
COMMON_MAIL_UNCERTAIN_WINDOW = timedelta(hours=23)


def send_mail(recipient_email: str, subject: str, body_text: str, body_html: str | None = None) -> None:
    provider = settings.mail_delivery_provider.strip().lower()
    if provider == "smtp":
        _send_smtp_mail(recipient_email, subject, body_text, body_html)
        return
    if provider == "resend":
        _send_resend_mail(recipient_email, subject, body_text, body_html)
        return
    raise RuntimeError(f"Unsupported MAIL_DELIVERY_PROVIDER: {settings.mail_delivery_provider}")


def _send_smtp_mail(recipient_email: str, subject: str, body_text: str, body_html: str | None = None) -> None:
    if not settings.smtp_host or not settings.smtp_from_email:
        raise RuntimeError("SMTP_HOST and SMTP_FROM_EMAIL must be configured.")

    message = EmailMessage()
    message["From"] = settings.smtp_from_email
    message["To"] = recipient_email
    message["Subject"] = subject
    message.set_content(body_text)
    if body_html:
        message.add_alternative(body_html, subtype="html")
        if "cid:zoj-wordmark" in body_html and LOGO_PATH.exists():
            html_part = message.get_payload()[-1]
            html_part.add_related(
                LOGO_PATH.read_bytes(),
                maintype="image",
                subtype="png",
                cid="<zoj-wordmark>",
                filename="zerone-online-judge.png",
            )

    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=settings.smtp_timeout_seconds) as smtp:
        if settings.smtp_use_tls:
            smtp.starttls()
        if settings.smtp_username:
            smtp.login(settings.smtp_username, settings.smtp_password or "")
        smtp.send_message(message)


def _send_resend_mail(recipient_email: str, subject: str, body_text: str, body_html: str | None = None) -> None:
    from_email = settings.resend_from_email or settings.smtp_from_email
    if not settings.resend_api_key or not from_email:
        raise RuntimeError("RESEND_API_KEY and RESEND_FROM_EMAIL or SMTP_FROM_EMAIL must be configured.")
    if resend is None:
        raise RuntimeError("resend package is not installed.")

    api_url = settings.resend_api_url.rstrip("/")
    if api_url.endswith("/emails"):
        api_url = api_url.removesuffix("/emails")
    resend.api_key = settings.resend_api_key
    resend.api_url = api_url
    params: dict[str, object] = {
        "from": from_email,
        "to": [recipient_email],
        "subject": subject,
        "text": body_text,
    }
    if body_html:
        params["html"] = body_html
        if "cid:zoj-wordmark" in body_html and LOGO_PATH.exists():
            params["attachments"] = [
                {
                    "filename": "zerone-online-judge.png",
                    "content": base64.b64encode(LOGO_PATH.read_bytes()).decode("ascii"),
                    "content_id": "zoj-wordmark",
                    "content_type": "image/png",
                }
            ]
    resend.Emails.send(params)


def deliver_direct_mail() -> None:
    for item in store.pending_mail(settings.mail_worker_batch_size):
        if is_internal_mail_recipient(str(item.recipient_email)):
            store.mark_mail_status(item.mail_queue_id, "canceled")
            print(f"[mail-worker] canceled internal recipient {item.mail_type} to {item.recipient_email}")
            continue
        current = store.mark_mail_status(item.mail_queue_id, "sending")
        if not current or current.status != "sending":
            continue
        try:
            send_mail(item.recipient_email, item.subject, item.body_text, item.body_html)
        except Exception as exc:
            store.mark_mail_status(item.mail_queue_id, "failed")
            print(f"[mail-worker] failed {item.mail_type} to {item.recipient_email}: {exc}")
        else:
            store.mark_mail_status(item.mail_queue_id, "sent")
            print(f"[mail-worker] sent {item.mail_type} to {item.recipient_email}")


def submit_shared_mail(item: MailQueueItem) -> dict:
    payload = {
        "delivery_id": item.mail_queue_id,
        "recipient": str(item.recipient_email),
        "subject": item.subject,
        "body_text": item.body_text,
        "body_html": item.body_html,
    }
    if item.mail_type in {"staff_otp", "general_otp", "participant_otp"}:
        payload["expires_at"] = int(item.created_at.timestamp()) + settings.otp_ttl_seconds
    elif item.mail_type in {"editor_auth_otp", "account_password_otp"}:
        payload["expires_at"] = int(item.created_at.timestamp()) + 300
    return sso_client.call("mail", payload)


def shared_mail_receipt(item: MailQueueItem, previously: str, accepted: bool) -> dict:
    if previously == "pending":
        return submit_shared_mail(item)
    path = f"mail/{item.mail_queue_id}"
    try:
        return sso_client.call(path + "/cancel" if previously == "canceled" else path, {})
    except AppError as error:
        if error.code != "mail_not_found":
            raise
        if previously == "canceled":
            return {"delivery_id": item.mail_queue_id, "status": "canceled"}
        if accepted or (item.last_attempt_at and now_utc() - item.last_attempt_at >= COMMON_MAIL_UNCERTAIN_WINDOW):
            # Completed provider receipts can expire. Recreating an accepted
            # delivery could send the original message twice.
            print(f"[mail-worker] missing common receipt {item.mail_queue_id}")
            return {"delivery_id": item.mail_queue_id, "status": "failed"}
        # A timeout can occur before the outbox insert or after its commit.
        # A status miss lets the durable handoff retry with the original ID.
        return submit_shared_mail(item)


def deliver_shared_mail() -> None:
    check_interval = timedelta(seconds=max(5, settings.mail_worker_poll_interval_seconds))
    retry_interval = timedelta(seconds=max(15, settings.mail_worker_poll_interval_seconds))
    # Allocate each phase its own batch so slow receipts do not starve new mail.
    for previous in ("canceled", "pending", "sending"):
        for _ in range(settings.mail_worker_batch_size):
            claim = store.claim_shared_mail(previous, retry_interval)
            if claim is None:
                break
            item, accepted = claim
            if previous == "pending" and item.status == "canceled":
                continue
            try:
                receipt = shared_mail_receipt(item, previous, accepted)
                status = receipt.get("status")
                if receipt.get("delivery_id") != item.mail_queue_id or status not in (
                    "queued", "sending", "sent", "failed", "canceled",
                ):
                    raise AppError(503, "mail_invalid_receipt", "공통 메일의 발송 응답을 확인할 수 없습니다.")
                sent_at = receipt.get("sent_at")
                delivered = datetime.fromtimestamp(sent_at, timezone.utc) if type(sent_at) is int else None
            except AppError as error:
                if error.code in {"mail_invalid", "mail_delivery_conflict"}:
                    store.reconcile_shared_mail(item.mail_queue_id, "failed", now_utc())
                    continue
                # Leave the persisted retry lease intact and give the remaining
                # phases their own chances even when this request fails.
                print(f"[mail-worker] common delivery retry {item.mail_queue_id}: {error.code}")
                break
            except (OverflowError, OSError, ValueError):
                print(f"[mail-worker] invalid common delivery timestamp {item.mail_queue_id}")
                continue
            store.reconcile_shared_mail(item.mail_queue_id, status, now_utc() + check_interval, delivered)


async def main() -> None:
    while True:
        store.enqueue_due_contest_reminders()
        if sso_client.enabled():
            deliver_shared_mail()
        else:
            deliver_direct_mail()
        await asyncio.sleep(settings.mail_worker_poll_interval_seconds)


if __name__ == "__main__":
    asyncio.run(main())
