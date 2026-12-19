"""Prewarm the shared disk bundle without loading testcase bytes into RAM."""
from datetime import timedelta, timezone
import hashlib
import json
import logging

import httpx
from sqlalchemy import select

from app.checker_profiles import checker_metadata
from app.judge_catalog import assignment_profile
from app.models import ContestStatus, now_utc
from app.orm_models import BundleWarmQueueItemRow, ContestRow, ProblemRow, ProblemAssetRow, TestcaseSetRow, TestcaseRow
from app.services.package_builder import is_editor_source_asset
from app.services.storage import object_storage
from app.settings import settings


LEAD = timedelta(minutes=30)
GRACE = timedelta(hours=24)
LOGGER = logging.getLogger(__name__)
LIVE = (ContestStatus.OPEN.value, ContestStatus.SCHEDULED.value, ContestStatus.RUNNING.value)


PROTECTED = (*LIVE, ContestStatus.ENDED.value, ContestStatus.FINALIZED.value, ContestStatus.ARCHIVED.value)


def protection_end(contest):
    if not contest or not contest.end_at or contest.status not in PROTECTED:
        return None
    until = aware(contest.end_at) + GRACE
    return int(until.timestamp()) if until > now_utc() else None


def read_receipt(cid, pid):
    path = receipt_key(cid, pid)
    if object_storage.size_bytes(path) is None:
        return {}
    try:
        data = json.loads(object_storage.read_bytes(path))
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def valid_key(key):
    return isinstance(key, str) and len(key) == 64 and all(c in "0123456789abcdef" for c in key)


def check_copy(store, client, cid, pid, until):
    saved = read_receipt(cid, pid)
    key = saved.get("key")
    if not valid_key(key):
        return False
    reply = client.request("POST", f"/prepared/{key}/protect?until={until}")
    healthy = bool(reply and reply.get("healthy"))
    # An edit may have raced a worker, or its notification may have been lost.
    # A healthy old bundle is never evidence that the current version is ready.
    if saved.get("problem_version_key"):
        with store._session() as db:
            healthy = healthy and current_version(store, db, cid, pid, lock=False) == saved["problem_version_key"]
    for previous, recipe in saved.get("protected_versions", {}).items():
        if previous == key or not valid_key(previous):
            continue
        try:
            copy = client.request("POST", f"/prepared/{previous}/protect?until={until}")
            if not copy or not copy.get("healthy"):
                # Only use the old immutable object references. A checksum
                # mismatch fails the upload instead of substituting new bytes.
                if recipe.get("problem", {}).get("problem_id") != pid:
                    continue
                version = upload_sources(client, recipe)
                restored = client.request("POST", f"/prepared?distribute=false&protect_until={until}",
                                          {"id": "prepare-" + version, "assignment": recipe})
                if not restored or restored.get("key") != previous:
                    LOGGER.warning("Previous contest version changed for %s/%s", cid, pid)
        except Exception:
            LOGGER.exception("Could not repair previous contest version for %s/%s", cid, pid)
    return healthy


def aware(date):
    return date if date.tzinfo else date.replace(tzinfo=timezone.utc)


def schedule(store):
    """One pass on worker startup and once a minute, including after rescheduling."""
    now = now_utc()
    with store._session() as db:
        last = select(BundleWarmQueueItemRow.started_at).where(
            BundleWarmQueueItemRow.problem_id == ProblemRow.problem_id,
            BundleWarmQueueItemRow.status.in_(("running", "succeeded")),
            BundleWarmQueueItemRow.bundle_storage_key.is_(None),
        ).order_by(BundleWarmQueueItemRow.started_at.desc()).limit(1).scalar_subquery()
        rows = db.execute(select(ContestRow.contest_id, ContestRow.start_at, ContestRow.end_at, ProblemRow.problem_id, last)
                          .join(ProblemRow, ProblemRow.contest_id == ContestRow.contest_id)
                          .where(ContestRow.status.in_(PROTECTED), ContestRow.deleted_at.is_(None),
                                 ContestRow.end_at > now - GRACE,
                                 select(TestcaseSetRow.testcase_set_id).where(
                                     TestcaseSetRow.problem_id == ProblemRow.problem_id,
                                     TestcaseSetRow.is_active.is_(True)).exists())).all()
    checks = []
    for cid, start, end, pid, started in rows:
        upcoming = aware(start) - LEAD
        if now >= upcoming and (not started or aware(started) < upcoming):
            store.enqueue_bundle_warm(cid, pid)
        elif settings.core_judge_enabled and (started or now >= upcoming):
            checks.append((cid, pid, int((aware(end) + GRACE).timestamp())))
    if not checks:
        return
    # Do not hold database locks across storage or Core requests. A temporary
    # outage is not evidence that every package has disappeared.
    from app.workers.core_judge import JudgeClient, _tls_verification
    with httpx.Client(verify=_tls_verification(), trust_env=False, follow_redirects=False) as http:
        client = JudgeClient(http)
        for cid, pid, until in checks:
            try:
                if not check_copy(store, client, cid, pid, until):
                    store.enqueue_bundle_warm(cid, pid)
            except httpx.TransportError:
                LOGGER.warning("Core unreachable during contest cache check")
                break
            except Exception:
                LOGGER.exception("Could not verify contest bundle %s/%s", cid, pid)


def current_version(store, db, contest_id, problem_id, *, lock=True):
    query = select(ProblemRow).where(ProblemRow.problem_id == problem_id, ProblemRow.contest_id == contest_id)
    problem = db.scalar(query.with_for_update() if lock else query)
    if not problem:
        return None
    active = db.scalar(select(TestcaseSetRow).where(TestcaseSetRow.problem_id == problem_id,
                                                   TestcaseSetRow.is_active.is_(True)))
    if not active:
        return None
    cases = db.scalars(select(TestcaseRow).where(TestcaseRow.testcase_set_id == active.testcase_set_id)
                       .order_by(TestcaseRow.display_order)).all()
    assets = db.scalars(select(ProblemAssetRow).where(ProblemAssetRow.problem_id == problem_id,
                        ProblemAssetRow.storage_key.contains('/package-files/')).order_by(ProblemAssetRow.created_at)).all()
    return store._judge_bundle_key(contest_id, problem, active.testcase_set_id, cases, assets)


def receipt_key(contest_id, problem_id):
    return f'contests/{contest_id}/problems/{problem_id}/judge-bundles/prepared-v1.json'


def upload_sources(client, payload):
    missing = client.prime(payload)
    for case in payload['testcases']:
        for field in ('input','output'):
            case[field+'_url']=client.upload(case[field+'_storage_key'],case[field+'_sha256'], missing=missing)
    for item in payload['package_files']:
        item['url']=client.upload(item['storage_key'],item['sha256'], missing=missing)
    return hashlib.sha256(json.dumps(payload,sort_keys=True).encode()).hexdigest()


def warm(store, contest_id, problem_id, *, expected_key=None):
    if not settings.core_judge_enabled:
        return None
    with store._session() as db:
        problem=db.get(ProblemRow,problem_id)
        if not problem or problem.contest_id!=contest_id:return None
        active=db.scalar(select(TestcaseSetRow).where(TestcaseSetRow.problem_id==problem_id,TestcaseSetRow.is_active.is_(True)))
        cases=db.scalars(select(TestcaseRow).where(TestcaseRow.testcase_set_id==active.testcase_set_id).order_by(TestcaseRow.display_order)).all() if active else []
        assets=db.scalars(select(ProblemAssetRow).where(ProblemAssetRow.problem_id==problem_id,
            ProblemAssetRow.storage_key.contains('/package-files/')).order_by(ProblemAssetRow.created_at)).all()
        current_key=store._judge_bundle_key(contest_id,problem,active.testcase_set_id,cases,assets) if active else None
        if not cases or (expected_key and current_key!=expected_key):return None
        contest = db.get(ContestRow, contest_id)
        labels = {"title": problem.title, "problem_code": problem.problem_code,
                  "contest_title": contest.title if contest else ""}
        until = protection_end(contest)
        distribute = (contest and contest.status in LIVE and
                      aware(contest.start_at) - LEAD <= now_utc() < aware(contest.end_at))
        payload={**assignment_profile('cpp17'),'submission':{'submission_id':'prepare','submission_kind':'bundle_warm','language':'cpp17','source_code':''},
            'problem':{'problem_id':problem_id},'testcases':[{'display_order':c.display_order,
                'input_storage_key':c.input_storage_key,'input_sha256':c.input_sha256,
                'output_storage_key':c.output_storage_key,'output_sha256':c.output_sha256}for c in cases],
            'package_files':[]}
        for a in assets:
            if is_editor_source_asset(a):continue
            role=next((r for r in ('checker','interactor','package-resource')if f'/package-files/{r}/' in a.storage_key),None)
            if role=='interactor' and a.asset_status!='active':continue
            if role:payload['package_files'].append({'role':role,'original_filename':a.original_filename,
                'sha256':a.sha256,'storage_key':a.storage_key,
                **(checker_metadata(a.original_filename,a.source_language)if role in {'checker','interactor'}else{})})
    from app.workers.core_judge import JudgeClient,_tls_verification
    with httpx.Client(verify=_tls_verification(),trust_env=False,follow_redirects=False) as http:
        client=JudgeClient(http)
        version = upload_sources(client, payload)
        payload["problem"].update(labels)
        with store._session() as db:
            if current_version(store,db,contest_id,problem_id) != current_key:
                return None
        endpoint = '/prepared' if distribute else '/prepared?distribute=false'
        if until:
            endpoint += ('&' if '?' in endpoint else '?') + f'protect_until={until}'
        result=client.request('POST',endpoint,{'id':'prepare-'+version,'assignment':payload})
    if result.get('enabled'):
        result['source_version']=version
        result['problem_version_key']=current_key
        # Serialize receipt updates with problem changes, never around uploads or HTTP calls.
        with store._session() as db:
            if current_version(store,db,contest_id,problem_id) != current_key:
                return None
            saved = dict(result)
            if until and valid_key(result.get("key")):
                # Keep references and checksums only, no test data or user code.
                # Repeated warming of the same content replaces one entry.
                previous = read_receipt(contest_id, problem_id)
                versions = previous.get("protected_versions", {})
                versions[result["key"]] = payload
                saved["protected_versions"] = versions
            object_storage.write_bytes(receipt_key(contest_id,problem_id),json.dumps(saved).encode())
        return result
    return None


def status(contest_id,problem_id):
    if not settings.core_judge_enabled:return None
    key=receipt_key(contest_id,problem_id)
    if object_storage.size_bytes(key) is None:return None
    saved=json.loads(object_storage.read_bytes(key))
    saved.pop('protected_versions', None)
    if not saved.get('key'):return None
    from app.workers.core_judge import JudgeClient,_tls_verification
    with httpx.Client(verify=_tls_verification(),trust_env=False,follow_redirects=False) as http:
        value=JudgeClient(http).request('GET','/prepared/'+saved['key'])
    return {**saved,**value} if value else None
