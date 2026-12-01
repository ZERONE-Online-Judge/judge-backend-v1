import asyncio
import time

from app.services.usage_ingest import purge_usage_events
from app.services.log_retention import cleanup_expired_logs
from app.services.notifications import cleanup_expired_notifications
from app.services.auth_cleanup import cleanup_expired_auth
from app.services.editor_judging import maintenance as cleanup_editor_judging
from app.services.discord_webhooks import process_next as deliver_discord_question

from app.services.store import store
from app.settings import settings


async def run_forever() -> None:
    next_usage_cleanup = 0.0
    next_log_cleanup = 0.0
    next_notification_cleanup = 0.0
    next_auth_cleanup = 0.0
    next_editor_cleanup = 0.0
    while True:
        if time.monotonic() >= next_editor_cleanup:
            try:
                await asyncio.to_thread(cleanup_editor_judging)
            except Exception as exc:
                print(f"[notice-worker] Editor execution cleanup failed: {type(exc).__name__}", flush=True)
            next_editor_cleanup = time.monotonic() + 60
        if time.monotonic() >= next_auth_cleanup:
            try:
                removed = await asyncio.to_thread(cleanup_expired_auth)
                next_auth_cleanup = time.monotonic() + (60 if any(count >= 1000 for count in removed.values()) else 3600)
            except Exception as exc:
                print(f"[notice-worker] authentication cleanup failed: {type(exc).__name__}", flush=True)
                next_auth_cleanup = time.monotonic() + 60
        if time.monotonic() >= next_notification_cleanup:
            try:
                removed = await asyncio.to_thread(cleanup_expired_notifications, store)
                batch = max(1, min(settings.notification_cleanup_batch_size, 5000))
                next_notification_cleanup = time.monotonic() + (
                    1 if removed >= batch else settings.notification_cleanup_interval_seconds)
                if removed:
                    print(f"[notice-worker] expired notifications removed: {removed}", flush=True)
            except Exception as exc:
                print(f"[notice-worker] notification cleanup failed: {type(exc).__name__}", flush=True)
                next_notification_cleanup = time.monotonic() + settings.notification_cleanup_interval_seconds
        if time.monotonic() >= next_log_cleanup:
            try:
                removed = await asyncio.to_thread(cleanup_expired_logs)
                batch = max(1, min(settings.log_cleanup_batch_size, 5000))
                next_log_cleanup = time.monotonic() + (60 if any(count >= batch for count in removed.values()) else 3600)
                if any(removed.values()):
                    print(f"[notice-worker] expired logs removed: {removed}", flush=True)
            except Exception as exc:
                print(f"[notice-worker] log cleanup failed: {type(exc).__name__}", flush=True)
                next_log_cleanup = time.monotonic() + 60
        if time.monotonic() >= next_usage_cleanup:
            try:
                removed = purge_usage_events()
                next_usage_cleanup = time.monotonic() + (60 if removed >= 10000 else 3600)
            except Exception as exc:
                print(f"[notice-worker] usage cleanup failed: {exc}")
                next_usage_cleanup = time.monotonic() + 60
        try:
            created_count = store.enqueue_due_contest_emergency_notices()
            if created_count:
                print(f"[notice-worker] created {created_count} scheduled emergency notices")
        except Exception as exc:
            print(f"[notice-worker] failed to create scheduled emergency notices: {exc}")
        await asyncio.sleep(settings.notice_worker_poll_interval_seconds)


async def run_discord_forever() -> None:
    while True:
        try:
            delivered = await asyncio.to_thread(deliver_discord_question)
        except Exception as exc:
            print(f"[notice-worker] Discord delivery failed: {type(exc).__name__}", flush=True)
            delivered = False
        await asyncio.sleep(0.1 if delivered else settings.notice_worker_poll_interval_seconds)


async def run_notice_and_discord() -> None:
    async with asyncio.TaskGroup() as workers:
        workers.create_task(run_forever())
        workers.create_task(run_discord_forever())


def main() -> None:
    asyncio.run(run_notice_and_discord())


if __name__ == "__main__":
    main()
