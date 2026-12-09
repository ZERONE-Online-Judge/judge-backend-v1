"""Catch a relay-only CA mount before either API color is deployed."""
import copy
import importlib.util
from pathlib import Path

import pytest


ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location("core_tls", ROOT / "deploy/core_judge_tls.py")
tls = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tls)


def deployment(tmp_path):
    ca = tmp_path / "core.crt"
    ca.write_text("test CA")
    service = {"environment": {"CORE_JUDGE_API_URL": "https://core/api", "CORE_JUDGE_CA_FILE": "/certs/core.crt"},
               "volumes": [{"type": "bind", "source": str(ca), "target": "/certs/core.crt", "read_only": True}]}
    return {"services": {name: copy.deepcopy(service) for name in tls.SERVICES}}


def test_all_core_callers_receive_the_private_ca(tmp_path):
    assert tls.validate(deployment(tmp_path))["core_judge_tls_mounts"] == list(tls.SERVICES)
    assert 'python3 "$DEPLOY_DIR/core_judge_tls.py"' in (ROOT / "deploy/bluegreen.sh").read_text()


@pytest.mark.parametrize("name", tls.SERVICES)
@pytest.mark.parametrize("failure", ("missing", "writable", "missing-file", "wrong-target"))
def test_reject_unusable_ca_mount_for_each_caller(tmp_path, name, failure):
    config = deployment(tmp_path)
    mounts = config["services"][name]["volumes"]
    if failure == "missing":
        mounts.clear()
    elif failure == "writable":
        mounts[0]["read_only"] = False
    elif failure == "missing-file":
        mounts[0]["source"] += ".missing"
    else:
        mounts[0]["target"] = "/certs-other"
    with pytest.raises(ValueError, match=name):
        tls.validate(config)


def test_accept_readonly_certificate_directory(tmp_path):
    config = deployment(tmp_path)
    for service in config["services"].values():
        service["volumes"][0].update(source=str(tmp_path), target="/certs")
    assert len(tls.validate(config)["core_judge_tls_mounts"]) == 4


def test_public_ca_or_disabled_core_does_not_need_a_mount():
    assert tls.validate({"services": {}})["core_judge_tls_mounts"] == []
