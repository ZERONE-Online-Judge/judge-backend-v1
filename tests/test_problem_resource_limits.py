from app.judge_catalog import assignment_profile, runtime_profile_id
"""Package and Editor snapshot limits share a backwards-compatible base range."""
import pytest

from app.services.editor_judging import Snapshot
from app.services.problem_archive import ArchiveProblem, ResourceLimit


def snapshot_payload(time_ms, memory_mb):
    return {
        **assignment_profile('cpp17'), 'format': 'zoj-editor-judge-v1', 'operation_id': 'a' * 32, 'project_id': 'b' * 32,
        'context_hash': 'c' * 64, 'time_limit_ms': time_ms, 'memory_limit_mb': memory_mb,
        'source': {'name': 'main.cpp', 'language': 'cpp17', 'sha256': 'd' * 64},
        'testcases': [{'index': 1, 'input_sha': 'e' * 64, 'answer_sha': 'f' * 64}],
        'resources': [{'name': 'checker.cpp', 'role': 'checker', 'source_language':'cpp17', 'runtime_profile_id':runtime_profile_id('cpp17'), 'sha256': '0' * 64}],
    }


@pytest.mark.parametrize('time_ms,memory_mb', [(100, 16), (1234, 16), (250, 4), (15000, 4), (15000, 1024)])
def test_editor_snapshot_preserves_declared_base_limits(time_ms, memory_mb):
    parsed = Snapshot.model_validate(snapshot_payload(time_ms, memory_mb))
    assert (parsed.time_limit_ms, parsed.memory_limit_mb) == (time_ms, memory_mb)


@pytest.mark.parametrize('field,value', [('time_limit_ms', 99), ('time_limit_ms', 15001),
                                       ('memory_limit_mb', 3), ('memory_limit_mb', 1025)])
def test_import_and_snapshot_base_limits_remain_bounded(field, value):
    problem = {'problem_code': 'A', 'title': 'Boundary', 'statement': 'Read input.',
               'time_limit_ms': 1000, 'memory_limit_mb': 128, 'display_order': 1, field: value}
    with pytest.raises(ValueError):
        ArchiveProblem.model_validate(problem)
    snapshot = snapshot_payload(1000, 128)
    snapshot[field] = value
    with pytest.raises(ValueError):
        Snapshot.model_validate(snapshot)


@pytest.mark.parametrize('field,value', [('time_limit_ms', 15000), ('memory_limit_mb', 4)])
def test_explicit_language_limits_keep_their_original_range(field, value):
    with pytest.raises(ValueError):
        ResourceLimit.model_validate({field: value})
