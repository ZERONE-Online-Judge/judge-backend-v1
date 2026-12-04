"""Release paths must build and back up the catalog selected by the controller."""

import importlib.util
from pathlib import Path
import subprocess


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
