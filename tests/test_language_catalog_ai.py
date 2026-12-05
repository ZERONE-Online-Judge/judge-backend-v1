import base64
import json
from types import SimpleNamespace

import pytest

from app.judge_catalog import ACTIVE_LANGUAGES, CATALOG_ID, CATALOG_DIGEST, PROFILES, bundle_profile
from app.services import verification_agent as agent
from app.services import verification_agent_tools as caps
from app.services import verification_workspace as workspace
from app.services import verification_probe_checks as probes
from app.services import judge_performance


def test_workspace_candidates_and_registered_source_metadata_support_all_profiles():
    for language in ACTIVE_LANGUAGES:
        state={'workspace':{'candidate'+PROFILES[language]['sourceExtension']:base64.b64encode(b'source').decode()},'artifacts':{}}
        path=next(iter(state['workspace']))
        result=workspace.handle(None,None,state,{},'workspace_candidate',{'path':path,'language':language,'purpose':'repair'},'call')
        assert state['artifacts'][result['artifact_id']]['language']==language
        # A Java 17/C++14 source cannot silently become Java21/C++17 on reference replay.
        code,actual=caps.artifact({'artifacts':{}}, {'ref':{'name':path,'category':'reference','text':'source','source_language':language}},'ref','cpp17')
        assert code=='source' and actual==language


def test_agent_language_tool_schema_and_current_measurements_do_not_relabel_history():
    tool=next(item for item in agent.TOOLS if item['name']=='estimate_runtime')
    assert tool['parameters']['properties']['language']['enum']==list(ACTIVE_LANGUAGES)
    reference=judge_performance.reference()
    assert reference['benchmark']['available_for_current_catalog'] is True
    assert reference['benchmark']['catalog_id']==CATALOG_ID
    for language in ACTIVE_LANGUAGES:
        estimate=judge_performance.estimate(language,'linear',100,1,catalog_id=CATALOG_ID,catalog_digest=CATALOG_DIGEST)
        assert estimate['historical_measurement'] is False
        assert estimate['catalog_digest']==CATALOG_DIGEST
    with pytest.raises(ValueError,match='현재 언어 버전의 성능 실측이 없습니다'):
        judge_performance.estimate('cpp17','linear',100,1,catalog_id=CATALOG_ID,catalog_digest='wrong-generation')


@pytest.mark.parametrize('language',['c17','cpp14','cpp23','python311','python313','python314','pypy3'])
def test_immutable_probe_checks_compile_with_declared_profile(monkeypatch,language):
    monkeypatch.setattr(workspace,'configured',lambda:True)
    monkeypatch.setattr(workspace,'handle',lambda *args:None)
    monkeypatch.setattr(caps,'file_bytes',lambda files,fid:b'source')
    suffix=PROFILES[language]['sourceExtension']
    files={'validator':{'storage_key':'/validator/source'+suffix,'name':'source'+suffix,'source_language':language}}
    state={'workspace':{}}
    args={'input':'1','expected_output':'2','validator_id':'validator','reference_id':''}
    assert probes.check(SimpleNamespace(context_hash='a'*64),{},state,files,args,{'call_id':'x'}) is None
    path=next(key for key in state['workspace'] if key.endswith('/config.json'))
    config=json.loads(base64.b64decode(state['workspace'][path]))
    assert config['validator']['language']==language
    assert config['validator']['compile'][0]==PROFILES[language]['compile'][0]
    assert config['validator']['run'][0].startswith(('/opt/zoj/','/usr/local/bin/','./'))


def test_playground_request_profile_cannot_be_reused_with_another_generation():
    import importlib.util
    from pathlib import Path
    spec=importlib.util.spec_from_file_location('catalog_playground_service',Path(__file__).parents[1]/'playground/service.py')
    service=importlib.util.module_from_spec(spec);spec.loader.exec_module(service)
    with pytest.raises(ValueError,match='runtime_catalog_mismatch'):
        service._execute({**bundle_profile(),'catalog_digest':'0'*64})
