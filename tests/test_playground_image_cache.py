"""The release cache is evidence-bound; tests never contact a Docker daemon."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("image_cache", ROOT / "deploy/ensure_playground_image.py")
cache = importlib.util.module_from_spec(spec)
sys.path.insert(0, str(ROOT / "deploy"))
spec.loader.exec_module(cache)


@pytest.fixture
def fake_docker(tmp_path):
    binding, files = cache.context()
    state = tmp_path / "docker.json"
    state.write_text(json.dumps({"binding": binding, "id": "sha256:" + "d" * 64,
                                 "catalog": binding["catalog_digest"], "exists": True,
                                 "probe_ok": True, "calls": []}))
    binary = tmp_path / "bin/docker"
    binary.parent.mkdir()
    binary.write_text("#!" + sys.executable + "\n" + '''import hashlib,json,os,sys
from pathlib import Path
p=Path(os.environ['FAKE_DOCKER_STATE']);s=json.loads(p.read_text());a=sys.argv[1:];s['calls'].append(a)
def save():p.write_text(json.dumps(s))
if a[:2]==['image','inspect']:
 save()
 if not s['exists']:raise SystemExit(1)
 print(json.dumps({'id':s['id'],'labels':{'org.zoj.judge.catalog.digest':s['catalog']}}))
elif a[0]=='run':
 save();binding=s['binding'];hashes=dict(binding['source_sha256'])
 if not s['probe_ok']:hashes['sandbox.py']='0'*64
 print(json.dumps({'catalog_digest':binding['catalog_digest'],'source_sha256':hashes}))
elif a[0]=='build':
 context=Path(a[-1]);s['built_files']=sorted(str(x.relative_to(context)) for x in context.rglob('*') if x.is_file())
 s['built_sources']={name:hashlib.sha256((context/name).read_bytes()).hexdigest() for name in s['binding']['source_sha256']}
 s['exists']=True;s['catalog']=s['binding']['catalog_digest'];s['id']='sha256:'+'e'*64;save()
else:save();raise SystemExit(1)
''')
    binary.chmod(0o755)
    env = {**os.environ, "PATH": str(binary.parent) + os.pathsep + os.environ["PATH"],
           "FAKE_DOCKER_STATE": str(state)}
    receipt = tmp_path / "private/receipt.json"
    def invoke(*args):
        return subprocess.run([sys.executable, str(ROOT / "deploy/ensure_playground_image.py"),
                               "--receipt", str(receipt), *args], env=env, text=True, capture_output=True)
    def adopt():
        return invoke("--adopt-existing", "--expected-image-id", "sha256:" + "d" * 64,
                      "--expected-context-tree", binding["context_tree"])
    return binding, files, state, receipt, invoke, adopt


def test_explicit_adoption_and_valid_cache_reuse_never_build(fake_docker):
    binding, files, state, receipt, invoke, adopt = fake_docker
    assert adopt().returncode == 0
    assert stat.S_IMODE(receipt.stat().st_mode) == 0o600
    assert invoke().returncode == 0
    recorded = json.loads(state.read_text())
    assert not any(call[0] == "build" for call in recorded["calls"])
    probes = [call for call in recorded["calls"] if call[0] == "run"]
    assert len(probes) == 2
    for call in probes:
        for flag, value in [("--network", "none"), ("--pids-limit", "32"), ("--memory", "256m"),
                            ("--memory-swap", "256m"), ("--user", "65534:65534")]:
            assert call[call.index(flag) + 1] == value
        assert "--read-only" in call and "--rm" in call
        assert "--mount" not in call and "--volume" not in call and "--env" not in call
        assert "sha256:" + "d" * 64 in call
        assert binding["image"] not in call, "Probe must execute the immutable image ID"


@pytest.mark.parametrize("mismatch", ["missing-receipt", "context", "image", "catalog"])
def test_no_receipt_or_any_binding_mismatch_builds_and_verifies(fake_docker, mismatch):
    binding, files, state, receipt, invoke, adopt = fake_docker
    if mismatch != "missing-receipt":
        assert adopt().returncode == 0
        if mismatch == "context":
            value = json.loads(receipt.read_text())
            value["context_sha256"] = "0" * 64
            receipt.write_text(json.dumps(value))
        else:
            value = json.loads(state.read_text())
            value["id" if mismatch == "image" else "catalog"] = "sha256:" + "f" * 64 if mismatch == "image" else "0" * 64
            state.write_text(json.dumps(value))
    result = invoke()
    assert result.returncode == 0, result.stderr
    recorded = json.loads(state.read_text())
    assert sum(call[0] == "build" for call in recorded["calls"]) == 1
    assert recorded["built_files"] == sorted(files)
    assert {"Dockerfile.runner", "runtime-build/install-toolchains.py", "runtime-build/toolchains.lock.json"} <= set(recorded["built_files"])
    assert recorded["built_sources"] == binding["source_sha256"]
    assert json.loads(receipt.read_text())["image_id"] == "sha256:" + "e" * 64


def test_bad_post_build_probe_never_replaces_the_existing_receipt(fake_docker):
    binding, files, state, receipt, invoke, adopt = fake_docker
    assert adopt().returncode == 0
    original = receipt.read_bytes()
    value = json.loads(state.read_text()); value["probe_ok"] = False; state.write_text(json.dumps(value))
    result = invoke()
    assert result.returncode != 0
    assert "failed its catalog/source probe" in result.stderr
    assert receipt.read_bytes() == original


def test_adoption_requires_exact_pinned_image_and_complete_context(fake_docker):
    binding, files, state, receipt, invoke, adopt = fake_docker
    result = invoke("--adopt-existing", "--expected-image-id", "sha256:" + "d" * 64,
                    "--expected-context-tree", "0" * 40)
    assert result.returncode != 0 and not receipt.exists()
    assert not any(call[0] == "build" for call in json.loads(state.read_text())["calls"])


def test_actual_context_binds_runtime_build_and_source_bytes():
    binding, files = cache.context()
    assert binding["context_tree"] == subprocess.check_output(["git", "rev-parse", "HEAD:playground"], cwd=ROOT, text=True).strip()
    assert len(binding["context_sha256"]) == 64
    assert binding["source_sha256"]["sandbox.py"] == hashlib.sha256((ROOT / "playground/sandbox.py").read_bytes()).hexdigest()
    assert "runtime-build/install-toolchains.py" in files
    assert "runtime-build/toolchains.lock.json" in files
