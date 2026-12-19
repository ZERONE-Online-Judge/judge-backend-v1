import asyncio
import logging
import time

from app.services.prepared_judging import schedule

from app.services.store import store
from app.settings import settings


async def run_forever() -> None:
    next_scan = 0
    while True:
        if settings.core_judge_enabled and time.monotonic() >= next_scan:
            next_scan = time.monotonic() + 60
            try:
                schedule(store)
            except Exception:
                logging.exception("Could not schedule upcoming contest bundles")
        jobs = store.claim_bundle_warm_jobs(settings.bundle_worker_batch_size, settle_seconds=3)
        if not jobs:
            await asyncio.sleep(settings.bundle_worker_poll_interval_seconds)
            continue
        for job_id, contest_id, problem_id, attempts, storage_key in jobs:
            try:
                bundle = store.warm_problem_judge_bundle(contest_id, problem_id, expected_key=storage_key)
            except Exception as exc:
                requeue = attempts < settings.bundle_worker_max_attempts
                store.fail_bundle_warm_job(job_id, str(exc), requeue=requeue)
                print(f"[bundle-worker] failed job={job_id} contest={contest_id} problem={problem_id} requeue={requeue}: {exc}")
            else:
                store.complete_bundle_warm_job(job_id)
                if bundle:
                    print(f"[bundle-worker] warmed contest={contest_id} problem={problem_id}")


def main() -> None:
    asyncio.run(run_forever())


if __name__ == "__main__":
    main()
