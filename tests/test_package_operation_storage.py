"""Merged Compose overrides must retain one persistent operation registry."""
import copy
import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location('package_storage', Path(__file__).parents[1] / 'deploy/package_operation_storage.py')
storage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(storage)


def deployment():
    return {'services': {name: {'environment': {'PACKAGE_OPERATION_ROOT': '/var/lib/zoj-package-operations'},
        'volumes': [{'type': 'volume', 'source': 'package_operations', 'target': '/var/lib/zoj-package-operations'}]}
        for name in storage.SERVICES}, 'volumes': {'package_operations': {}}}


def test_both_api_colors_and_recovery_worker_share_one_persistent_mount():
    assert storage.validate(deployment())['persistent_package_operation_storage'] is True


@pytest.mark.parametrize('change', ['missing', 'readonly', 'bind', 'different-root', 'different-volume', 'tmp', 'undeclared'])
def test_override_that_breaks_recovery_fails_closed(change):
    config = deployment()
    worker = config['services']['notice-worker']
    if change == 'missing':
        worker['volumes'] = []
    elif change == 'readonly':
        worker['volumes'][0]['read_only'] = True
    elif change == 'bind':
        worker['volumes'][0]['type'] = 'bind'
    elif change == 'different-root':
        worker['environment']['PACKAGE_OPERATION_ROOT'] = '/other'
    elif change == 'different-volume':
        worker['volumes'][0]['source'] = 'other'
        config['volumes']['other'] = {}
    elif change == 'tmp':
        worker['environment']['PACKAGE_OPERATION_ROOT'] = '/tmp/package'
        worker['volumes'][0]['target'] = '/tmp/package'
    elif change == 'undeclared':
        config['volumes'].clear()
    with pytest.raises(ValueError):
        storage.validate(config)


def test_real_compose_declares_exact_shared_storage_and_deploy_preflight():
    import yaml
    root = Path(__file__).parents[1]
    config = yaml.safe_load((root / 'deploy/compose.backend.yaml').read_text())
    # Model only Compose's short volume-syntax normalization; no Docker needed.
    for name in storage.SERVICES:
        config['services'][name]['volumes'] = [dict(zip(('source', 'target'), item.split(':')[:2]), type='volume')
            for item in config['services'][name]['volumes'] if item.startswith('package_operations:')]
    assert storage.validate(config)['services'] == list(storage.SERVICES)
    assert 'package_operations:' not in str(config['services']['bundle-worker'].get('volumes', []))
    script = (root / 'deploy/bluegreen.sh').read_text()
    assert 'compose config --format json | python3 "$DEPLOY_DIR/package_operation_storage.py"' in script
