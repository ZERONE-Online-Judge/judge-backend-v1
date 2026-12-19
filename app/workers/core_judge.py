from app.judge_catalog import CATALOG_CAPABILITY, assignment_profile
from app.submission_catalog import require_current as require_current_catalog
"""Persist Contest handoffs without forwarding product-owned storage URLs."""

import hashlib
import logging
import ssl
import tempfile
import time
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
from contextvars import ContextVar
from itertools import islice
from pathlib import Path
from threading import Event, Lock, Thread
from urllib.parse import unquote, urlsplit

import httpx
from sqlalchemy import case, select
from sqlalchemy.exc import SQLAlchemyError, TimeoutError as DatabasePoolTimeout

from app.language_limits import agent_problem
from app.models import JUDGE_FINAL_STATUSES, JudgeJobStatus, SubmissionStatus, now_utc
from app.orm_models import ContestRow, CoreJudgeDispatchRow, JudgeJobRow
from app.services import core_judge_status, editor_judging, rejudging, verification_execution
from app.services.errors import TestcaseResultsInvalid
from app.services.judging_inputs import MAX_INLINE_JUDGE_BUNDLE_BYTES, individual_judge_files_marker
from app.services.storage import object_storage
from app.services.store import store
from app.settings import settings


LOGGER = logging.getLogger(__name__)
# Materialization runs concurrently on one shared HTTP client.
cache_job = ContextVar("cache_job", default=None)
NODE = core_judge_status.RELAY_NODE_NAME
CAPABILITIES = [CATALOG_CAPABILITY, "judge-zoj-runtime-v1", "judge-icpc-languages-v1", editor_judging.FULL_VERIFICATION,
                editor_judging.SUBTASKS, editor_judging.INTERACTIVE, verification_execution.CAPABILITY]
CHUNK_BYTES = 1024 * 1024
PREPARATION_WORKERS = 2
ARTIFACT_CACHE_SECONDS = 30
ARTIFACT_CACHE_SIZE = 4096
SYSTEM_ERROR = {"final_status": "system_error", "judge_message": "공용 채점 실행을 완료하지 못했습니다."}


class DispatchRejected(ValueError):
    """The assignment cannot be judged with the original immutable input."""


class ArtifactTooLarge(DispatchRejected):
    """Core rejected one artifact because it exceeded the upload limit."""


class ArtifactMissing(httpx.HTTPStatusError):
    """Core retired an artifact between preparation and job creation."""


def _tls_verification() -> ssl.SSLContext | bool:
    if settings.core_judge_ca_file:
        return ssl.create_default_context(cafile=settings.core_judge_ca_file)
    return True


class JudgeClient:
    def __init__(self, http):
        self.http = http
        self.base = settings.core_judge_api_url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {settings.core_judge_token.get_secret_value()}"}
        self.artifacts = OrderedDict()
        self.uploads = {}
        self.artifact_lock = Lock()

    def request(self, method, path, payload=None, *, raw=False, content=None, length=None, source_job_id=None):
        if path == "/health":
            return self.http.get(self.base + path).is_success
        headers = self.headers.copy()
        if path.startswith("/artifacts/") and cache_job.get():
            headers["X-ZOJ-Judge-Job-Id"] = cache_job.get()
        if length is not None:
            headers["Content-Length"] = str(length)
        if source_job_id is not None:
            headers["X-ZOJ-Source-Job-Id"] = source_job_id
        reply = self.http.request(
            method, self.base + "/judge/v1/contest" + path,
            json=payload, content=content,
            headers=headers,
            timeout=httpx.Timeout(120 if content is not None or raw else 12, connect=4),
        )
        if reply.status_code == 404 and method in {"GET", "DELETE", "HEAD"}:
            return None
        if not reply.is_success:
            try:
                code = reply.json().get("error", {}).get("code")
            except (ValueError, AttributeError):
                code = None
            if reply.status_code == 409 and code == "artifact_missing":
                raise ArtifactMissing("Core Judge artifact is missing", request=reply.request, response=reply)
            if reply.status_code == 413 and method == "PUT" and path.startswith("/artifacts/"):
                raise ArtifactTooLarge("Core Judge artifact exceeds the upload limit")
            if reply.status_code in {400, 409, 413, 422}:
                raise DispatchRejected("Core Judge rejected the immutable assignment")
            raise httpx.HTTPStatusError("Core Judge is temporarily unavailable", request=reply.request, response=reply)
        if method == "HEAD":
            return True
        body = reply.json()
        return body if raw else body["data"]

    def forget_artifacts(self):
        with self.artifact_lock:
            self.artifacts.clear()

    def prime(self, assignment):
        """Check a whole immutable batch before reading any MinIO objects."""
        hashes = {case.get(side + "_sha256") for case in assignment.get("testcases", ())
                  for side in ("input", "output") if not isinstance(case.get(side + "_text"), str)}
        hashes.update(item.get("sha256") for item in assignment.get("package_files", ())
                      if "inline_bytes_b64" not in item)
        now = time.monotonic()
        with self.artifact_lock:
            hashes = sorted(h for h in hashes if h and self.artifacts.get(h, (0,))[0] <= now)
        missing = set()
        for offset in range(0, len(hashes), 2000):
            chunk = hashes[offset:offset + 2000]
            try:
                reply = self.request("POST", "/artifacts/lookup", {"hashes": chunk})
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in (404, 405):
                    raise
                break  # A previous Core release still supports individual HEAD.
            if not isinstance(reply, dict) or not isinstance(reply.get("present"), list):
                break
            present = set(reply["present"])
            if not present.issubset(chunk):
                raise DispatchRejected("Unexpected artifact lookup result")
            missing.update(set(chunk) - present)
            with self.artifact_lock:
                for checksum in present:
                    self.artifacts[checksum] = (now + ARTIFACT_CACHE_SECONDS, checksum)
                    self.artifacts.move_to_end(checksum)
                while len(self.artifacts) > ARTIFACT_CACHE_SIZE:
                    self.artifacts.popitem(last=False)
        return missing

    def upload(self, key, expected_hash=None, *, missing=()):
        identity = expected_hash or key
        with self.artifact_lock:
            cached = self.artifacts.get(identity)
            if cached and cached[0] > time.monotonic():
                self.artifacts.move_to_end(identity)
                return "artifact://" + cached[1]
            pending = self.uploads.get(identity)
            if pending is None:
                self.uploads[identity] = Future()
        if pending is not None:
            return "artifact://" + pending.result()

        try:
            checksum = self._upload(key, expected_hash, cached[1] if cached else None, expected_hash in missing)
            with self.artifact_lock:
                self.artifacts[identity] = (time.monotonic() + ARTIFACT_CACHE_SECONDS, checksum)
                self.artifacts.move_to_end(identity)
                if len(self.artifacts) > ARTIFACT_CACHE_SIZE:
                    self.artifacts.popitem(last=False)
                self.uploads.pop(identity).set_result(checksum)
        except BaseException as error:
            with self.artifact_lock:
                self.uploads.pop(identity).set_exception(error)
            raise
        return "artifact://" + checksum

    def _upload(self, key, expected_hash, cached_hash, missing=False):
        known_hash = expected_hash or cached_hash
        if known_hash and not missing and self.request("HEAD", "/artifacts/" + known_hash):
            return known_hash
        digest = hashlib.sha256()
        with object_storage.open_reader(key) as source, tempfile.SpooledTemporaryFile(max_size=CHUNK_BYTES) as copy:
            while data := source.read(CHUNK_BYTES):
                digest.update(data)
                copy.write(data)
            checksum = digest.hexdigest()
            if expected_hash and checksum != expected_hash:
                raise DispatchRejected("Contest judge input fingerprint changed")
            length = copy.tell()
            copy.seek(0)
            self.request("PUT", "/artifacts/" + checksum, content=iter(lambda: copy.read(CHUNK_BYTES), b""), length=length)
        return checksum


def register(secret):
    try:
        store.provision_node(NODE, secret, settings.core_judge_window)
    except ValueError:
        pass
    return store.register_node(NODE, secret, settings.core_judge_window, "core-bridge", CAPABILITIES, "core-v1").judge_node_id


def persist_claims(node_id, secret, slots):
    for claimed in store.claim_jobs(node_id, secret, slots, core_references=True) or []:
        job_id = claimed["judge_job_id"]
        lease = claimed["lease_token"]
        assignment = {key: value for key, value in claimed.items() if key not in {"judge_job_id", "lease_token"}}
        if isinstance(assignment.get("problem"), dict):
            assignment["problem"] = agent_problem(assignment["problem"])
        dispatch_id = hashlib.sha256(f"{job_id}:{lease}".encode()).hexdigest()
        with store._session() as db:
            live = db.scalar(select(JudgeJobRow).where(JudgeJobRow.judge_job_id == job_id).with_for_update())
            if not active(live, node_id, lease):
                continue
            if isinstance(assignment.get("problem"), dict) and assignment.get("contest_id"):
                title = db.scalar(select(ContestRow.title).where(ContestRow.contest_id == assignment["contest_id"]))
                if title:
                    assignment["problem"]["contest_title"] = title
            bulk = assignment.get("submission", {}).get("submission_kind") != "participant" or bool(rejudging.item_for_job(db, job_id))
            db.add(CoreJudgeDispatchRow(job_id=job_id, dispatch_id=dispatch_id, lease_token=lease,
                                        assignment=assignment, queue="bulk" if bulk else "normal"))
            db.commit()


def pending():
    with store._session() as db:
        rows = db.execute(select(CoreJudgeDispatchRow.job_id, CoreJudgeDispatchRow.dispatch_id, CoreJudgeDispatchRow.lease_token,
                                 CoreJudgeDispatchRow.queue).order_by(
                                     case((CoreJudgeDispatchRow.queue == "normal", 0), else_=1),
                                     CoreJudgeDispatchRow.created_at)).all()
        return list(rows)


def forget(dispatch_id):
    with store._session() as db:
        row = db.get(CoreJudgeDispatchRow, dispatch_id)
        if row:
            db.delete(row)
            db.commit()


def active(row, node_id, lease):
    return row is not None and (row.status, row.assigned_node_id, row.lease_token) == (JudgeJobStatus.RUNNING.value, node_id, lease)


def owns(job_id, node_id, lease):
    return owned_source_reference(job_id, node_id, lease) is not None


def owned_source_reference(job_id, node_id, lease):
    with store._session() as db:
        job = db.get(JudgeJobRow, job_id)
        if active(job, node_id, lease):
            return job.actor_receipt_id or job_id
        return None


def renew_all(secret, stop):
    interval = min(20, max(1, settings.judge_lease_timeout_seconds // 4))
    while not stop.is_set():
        try:
            for job_id, _, lease, _ in pending():
                try:
                    store.renew_judge_lease(job_id, secret, lease)
                except ValueError:
                    # Expired, cancelled or reclaimed. The relay will retire it.
                    continue
                except DatabasePoolTimeout:
                    LOGGER.warning("Contest judge lease renewal will retry for %s (database pool busy)", job_id)
        except Exception:
            LOGGER.exception("Could not renew Contest handoffs")
        stop.wait(interval)


def bundle_key(url):
    target = urlsplit(url or "")
    if target.scheme == "file" and not target.netloc and object_storage.backend != "minio":
        try:
            key = str(Path(unquote(target.path)).relative_to(Path(settings.local_object_storage_root)))
        except ValueError:
            return None
    elif target.scheme in {"http", "https"} and target.netloc == urlsplit(settings.public_base_url).netloc:
        prefix = f"/minio/{settings.object_storage_bucket}/"
        path = unquote(target.path)
        if not path.startswith(prefix):
            return None
        key = path.removeprefix(prefix)
    else:
        return None
    object_storage.validate_key(key)
    return key if key.startswith("contests/") and "/judge-bundles/" in key else None


def materialize(assignment, client, *, warm_missing=False):
    job = deepcopy(assignment)
    warm_verification = job.pop("warm_on_missing_bundle", False)
    key = job.pop("bundle_storage_key", None)
    legacy_key = bundle_key(job.pop("bundle_url", None))
    size = object_storage.size_bytes(key) if key else None
    if size is None:
        if (key and (warm_missing or warm_verification)
                and object_storage.size_bytes(individual_judge_files_marker(key)) is None):
            try:
                store.enqueue_missing_bundle(job["contest_id"], job["problem"]["problem_id"], key)
            except SQLAlchemyError:
                LOGGER.exception("Could not queue Contest bundle regeneration")
        key = legacy_key
        size = object_storage.size_bytes(key) if key else None
    cases = job.get("testcases", [])
    bundled = bool(
        size is not None and size <= MAX_INLINE_JUDGE_BUNDLE_BYTES
        and any(not isinstance(case.get("input_text"), str) or not isinstance(case.get("output_text"), str) for case in cases)
    )
    if bundled:
        try:
            job["bundle_url"] = client.upload(key)
        except ArtifactTooLarge:
            bundled = False
    missing = client.prime(job)
    for case in cases:
        for name in ("input", "output"):
            case.pop(name + "_url", None)
            if not isinstance(case.get(name + "_text"), str):
                case[name + "_url"] = client.upload(case[name + "_storage_key"], case.get(name + "_sha256"), missing=missing)
    for asset in job.get("package_files", []):
        asset.pop("url", None)
        if "inline_bytes_b64" not in asset:
            asset["url"] = client.upload(asset["storage_key"], asset.get("sha256"), missing=missing)
    return job


def apply_result(job_id, secret, lease, evidence, *, core_attempt=None):
    final = SubmissionStatus(evidence["final_status"])
    if final not in JUDGE_FINAL_STATUSES:
        raise DispatchRejected("Invalid final judge status")
    return store.report_judge_result(job_id, secret, lease, final, evidence.get("compile_message"),
                                     evidence.get("judge_message"), evidence.get("failed_testcase_order"),
                                     evidence.get("runtime_ms"), evidence.get("memory_kb"),
                                     testcase_results=evidence.get("testcase_results"), core_attempt=core_attempt)


def send_assignment(node_id, secret, entry, client, original):
    job_id, dispatch_id, lease, queue = entry
    try:
        try:
            require_current_catalog(original.get("submission", {}))
        except Exception:
            forget(dispatch_id)
            return None
        context = cache_job.set(dispatch_id)
        try:
            assignment = materialize(original, client, warm_missing=queue == "normal")
        finally:
            cache_job.reset(context)
        capabilities = [CATALOG_CAPABILITY]
        if any(f.get("role") == "interactor" for f in assignment.get("package_files", [])):
            capabilities.append(editor_judging.INTERACTIVE)
        language = assignment.get("submission", {}).get("language")
        assignment.update(assignment_profile(language))
        if assignment.get("scoring_mode") == "ioi":
            capabilities.append(editor_judging.SUBTASKS)
        elif assignment.get("collect_all_results"):
            capabilities.append(verification_execution.CAPABILITY)
        source_reference = owned_source_reference(job_id, node_id, lease)
        if source_reference is None:
            forget(dispatch_id)
            return None
        return client.request("POST", "/jobs", {"id": dispatch_id, "assignment": assignment,
                              "required_capabilities": capabilities, "queue": queue}, source_job_id=source_reference)
    except ArtifactMissing:
        # Revalidate against Core on the next pass rather than reusing a stale
        # positive cache entry after garbage collection or a storage restart.
        client.forget_artifacts()
        return None
    except DispatchRejected as error:
        LOGGER.warning("Core Judge could not validate Contest dispatch %s (dispatch_rejected: %s)", job_id, error)
        apply_result(job_id, secret, lease, SYSTEM_ERROR)
        forget(dispatch_id)
        return None


def send_preparation_batch(node_id, secret, batch, client):
    for entry, assignment in batch:
        try:
            send_assignment(node_id, secret, entry, client, assignment)
        except (httpx.HTTPError, OSError, DatabasePoolTimeout) as error:
            LOGGER.warning("Contest artifact preparation %s will be retried (%s)", entry.job_id, type(error).__name__)


def reconcile(node_id, secret, entry, client, prepare=None):
    job_id, dispatch_id, lease, queue = entry
    path = "/jobs/" + dispatch_id
    if not owns(job_id, node_id, lease):
        client.request("DELETE", path)
        forget(dispatch_id)
        return
    attempt = None
    try:
        result = client.request("GET", path)
        original = None
        if result is None or result["status"] in {"preparing", "judging"}:
            with store._session() as db:
                row = db.get(CoreJudgeDispatchRow, dispatch_id)
                if not row:
                    return
                original = row.assignment
        if result is None:
            if prepare is not None:
                prepare(entry, original)
                return
            result = send_assignment(node_id, secret, entry, client, original)
            if result is None:
                return
        status = result["status"]
        reported_attempt = result.get("attempts")
        if type(reported_attempt) is int and reported_attempt > 0:
            attempt = reported_attempt
        if status in {"completed", "failed", "cancelled"}:
            evidence = result.get("result")
            if evidence is None and result.get("result_available"):
                evidence = (client.request("GET", path + "/result", raw=True) or {}).get("result")
            if not evidence and (status == "completed" or result.get("result_available")):
                raise ValueError("Core Judge result is missing")
            apply_result(job_id, secret, lease, evidence or SYSTEM_ERROR, core_attempt=attempt)
            forget(dispatch_id)
        elif status in {"preparing", "judging"}:
            records = result.get("testcase_results") if original.get("collect_all_results") or original.get("scoring_mode") == "ioi" else None
            store.update_judge_progress(job_id, secret, lease, SubmissionStatus(status), result.get("progress_current"),
                                        result.get("progress_total"), progress_phase=result.get("progress_phase"),
                                        testcase_results=records or None, core_attempt=attempt)
    except (DispatchRejected, TestcaseResultsInvalid) as error:
        code, reason = (error.code, error.details["reason"]) if isinstance(error, TestcaseResultsInvalid) else ("dispatch_rejected", str(error))
        LOGGER.warning("Core Judge could not validate Contest dispatch %s (%s: %s)", job_id, code, reason)
        apply_result(job_id, secret, lease, SYSTEM_ERROR, core_attempt=attempt)
        forget(dispatch_id)


def reconcile_batch(node_id, secret, entries, client, prepare=None):
    for entry in entries:
        try:
            reconcile(node_id, secret, entry, client, prepare=prepare)
        except (ValueError, KeyError, OSError, httpx.HTTPError, DatabasePoolTimeout) as error:
            LOGGER.warning("Core Judge dispatch %s will be retried (%s)", entry.job_id, type(error).__name__)


def main():
    if not settings.core_judge_enabled:
        raise RuntimeError("Configure the Core Judge endpoint, token and local dispatch credential")
    verify = _tls_verification()
    secret = settings.core_judge_worker_secret.get_secret_value()
    node_id = register(secret)
    stop = Event()
    keeper = Thread(target=renew_all, args=(secret, stop), daemon=True)
    keeper.start()
    try:
        with (
            httpx.Client(verify=verify, timeout=httpx.Timeout(12, connect=4), trust_env=False, follow_redirects=False) as http,
            ThreadPoolExecutor(max_workers=PREPARATION_WORKERS, thread_name_prefix="contest-artifacts") as preparers,
        ):
            client = JudgeClient(http)
            preparing = {}
            next_status_poll = 0.0

            def prepare(entry, assignment):
                version = assignment.get("bundle_storage_key") or bundle_key(assignment.get("bundle_url"))
                group = version or entry.dispatch_id
                if group not in preparing:
                    waiting.setdefault(group, []).append((entry, assignment))

            while True:
                if settings.redis_url and time.monotonic() >= next_status_poll:
                    next_status_poll = time.monotonic() + 5
                    try:
                        capabilities = client.request("GET", "/capabilities")
                        core_judge_status.record_online_nodes(capabilities["online_nodes"])
                    except (httpx.HTTPError, KeyError, TypeError, ValueError):
                        # Keep relaying jobs even when no fresh status can be cached.
                        pass
                try:
                    for group, (future, _) in list(preparing.items()):
                        if future.done():
                            preparing.pop(group)
                            try:
                                future.result()
                            except Exception:
                                LOGGER.exception("Contest artifact preparation will be retried")
                    waiting = {}
                    in_flight = {dispatch_id for _, batch_ids in preparing.values() for dispatch_id in batch_ids}
                    entries = (entry for entry in pending() if entry.dispatch_id not in in_flight)
                    reconcile_batch(node_id, secret, entries, client, prepare=prepare)
                    available = PREPARATION_WORKERS - len(preparing)
                    for group, batch in islice(waiting.items(), available):
                        future = preparers.submit(send_preparation_batch, node_id, secret, batch, client)
                        preparing[group] = (future, {entry.dispatch_id for entry, _ in batch})
                    free = max(0, settings.core_judge_window - len(pending()))
                    store.update_node_heartbeat(node_id, secret, settings.core_judge_window, free,
                                                settings.core_judge_window - free, "core-bridge")
                    if free and client.request("GET", "/health"):
                        persist_claims(node_id, secret, min(free, 4))
                except httpx.HTTPError as error:
                    LOGGER.warning("Core Judge connection will be retried (%s)", type(error).__name__)
                except Exception:
                    LOGGER.exception("Could not relay Contest judge work")
                time.sleep(settings.core_judge_poll_seconds)
    finally:
        stop.set()
        keeper.join(timeout=5)


if __name__ == "__main__":
    main()
