"""Release paths must build and back up the catalog selected by the controller."""

import importlib.util
import ast
from pathlib import Path
import subprocess
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]


def test_runner_tag_matches_controller_catalog():
    spec = importlib.util.spec_from_file_location('release_catalog', ROOT / 'playground/judge_catalog.py')
    catalog = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(catalog)
    actual = subprocess.check_output(['python3', str(ROOT / 'deploy/playground_image.py')], text=True).strip()
    assert actual == 'zoj-verification-playground:catalog-' + catalog.CATALOG_DIGEST[:24]


def test_all_build_entrypoints_resolve_the_same_runner():
    for name in ('deploy/deploy-main-bluegreen.sh', 'deploy/setup-verification-playground.sh',
                 '.github/workflows/backend-ci-cd.yml'):
        text = (ROOT / name).read_text()
        assert 'playground_image.py' in text, name
        assert 'zoj-verification-playground:1' not in text, name
    configure = (ROOT / 'deploy/configure-playground-env.py').read_text()
    assert 'image = runner_image()' in configure
    deploy = (ROOT / 'deploy/deploy-main-bluegreen.sh').read_text()
    assert deploy.index('configure-playground-env.py') < deploy.index('up -d --build playground-control')


def test_smoke_execution_carries_the_real_catalog_contract():
    spec = importlib.util.spec_from_file_location('smoke_catalog', ROOT / 'playground/judge_catalog.py')
    catalog = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(catalog)
    source = ast.parse((ROOT / 'playground/smoke_check.py').read_text())
    function = next(node for node in source.body if isinstance(node, ast.FunctionDef) and node.name == 'run')
    received = []
    def execute(payload):
        catalog.assert_assignment_profile(payload)
        received.append(payload)
        return payload
    import base64, hashlib
    from uuid import uuid4
    namespace = {'service': SimpleNamespace(execute=execute), 'bundle_profile': catalog.bundle_profile,
                 'base64': base64, 'hashlib': hashlib, 'uuid4': uuid4}
    exec(compile(ast.Module(body=[function], type_ignores=[]), '<smoke-request>', 'exec'), namespace)
    namespace['run']('python main.py', {'main.py': 'print(4)'})
    assert received[0]['catalog_digest'] == catalog.CATALOG_DIGEST


def test_probe_smoke_uses_real_compile_and_run_commands():
    spec = importlib.util.spec_from_file_location('probe_catalog', ROOT / 'playground/judge_catalog.py')
    catalog = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(catalog)
    source = ast.parse((ROOT / 'playground/smoke_check.py').read_text())
    function = next(node for node in source.body if isinstance(node, ast.FunctionDef) and node.name == 'probe_plan')
    namespace = {'PROFILES': catalog.PROFILES}
    exec(compile(ast.Module(body=[function], type_ignores=[]), '<probe-plan>', 'exec'), namespace)
    for language in ('cpp17', 'python313'):
        plan = namespace['probe_plan']('validator', language, catalog.PROFILES[language]['sourceName'])
        assert plan['compile'] and plan['run']
        assert not any('{source}' in part or '{output}' in part for parts in ('compile', 'run') for part in plan[parts])
