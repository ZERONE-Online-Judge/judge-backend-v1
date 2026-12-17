"""Prewarm the shared disk bundle without loading testcase bytes into RAM."""
import hashlib
import json

import httpx
from sqlalchemy import select

from app.checker_profiles import checker_metadata
from app.judge_catalog import assignment_profile
from app.orm_models import ProblemRow, ProblemAssetRow, TestcaseSetRow, TestcaseRow
from app.services.package_builder import is_editor_source_asset
from app.services.storage import object_storage
from app.settings import settings


def receipt_key(contest_id, problem_id):
    return f'contests/{contest_id}/problems/{problem_id}/judge-bundles/prepared-v1.json'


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
        if expected_key and current_key!=expected_key:return None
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
        for case in payload['testcases']:
            for field in ('input','output'):
                case[field+'_url']=client.upload(case[field+'_storage_key'],case[field+'_sha256'])
        for item in payload['package_files']:
            item['url']=client.upload(item['storage_key'],item['sha256'])
        version=hashlib.sha256(json.dumps(payload,sort_keys=True).encode()).hexdigest()
        result=client.request('POST','/prepared',{'id':'prepare-'+version,'assignment':payload})
    if result.get('enabled'):
        result['source_version']=version
        result['problem_version_key']=current_key
        object_storage.write_bytes(receipt_key(contest_id,problem_id),json.dumps(result).encode())
        return result
    return None


def status(contest_id,problem_id):
    if not settings.core_judge_enabled:return None
    key=receipt_key(contest_id,problem_id)
    if object_storage.size_bytes(key) is None:return None
    saved=json.loads(object_storage.read_bytes(key))
    if not saved.get('key'):return None
    from app.workers.core_judge import JudgeClient,_tls_verification
    with httpx.Client(verify=_tls_verification(),trust_env=False,follow_redirects=False) as http:
        value=JudgeClient(http).request('GET','/prepared/'+saved['key'])
    return {**saved,**value} if value else None
