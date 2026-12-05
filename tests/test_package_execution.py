"""Package tools use current, authenticated opaque execution, never host tools."""
import base64
from contextlib import contextmanager
from io import BytesIO
import gzip
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
from pydantic import SecretStr
import pytest

from app.judge_catalog import ACTIVE_LANGUAGES, CATALOG_ID, CATALOG_DIGEST, profile_for_language, runtime_profile_id
from app.models import ProblemAsset
from app.routers.operator import ProblemAssetCreateRequest
from app.services import package_builder as builder, package_execution as execution
from app.services.editor_protocol import unpack
from app.settings import settings


def result(artifacts=None, **updates):
    return {"status": "ok", "exit_code": 0, "output_base64": "", "stderr": "",
            "artifacts": {name: base64.b64encode(content).decode() for name, content in (artifacts or {}).items()}, **updates}


@pytest.fixture(autouse=True)
def isolated_operation_root(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "package_operation_root", str(tmp_path / "package-operations"))


@pytest.fixture
def source(monkeypatch):
    data = {"source": b"synthetic source", "header": b"// testlib\xff raw bytes\n"}
    @contextmanager
    def reader(key):
        yield BytesIO(data[key])
    monkeypatch.setattr(builder.object_storage, "open_reader", reader)
    return data


@pytest.mark.parametrize("language", ACTIVE_LANGUAGES)
def test_all22_package_tool_plans_preserve_language_and_artifacts(source, monkeypatch, tmp_path, language):
    profile = profile_for_language(language)
    artifact = {"executable": "program", "classes": "Main.class", "jar": "program.jar",
                "javascript": "Main.js", "directory": "published/Main"}.get(profile["artifact"])
    calls = []
    def opaque(config, files):
        calls.append((config, files))
        assert config["language_profile_id"] == runtime_profile_id(language)
        assert files["testlib.h"][0] == source["header"]
        if config["compile_language"]:
            assert config["compile_language"] == language
            return result({artifact: b"synthetic compiler bytes"} if artifact else {})
        if artifact:
            assert files[artifact] == (b"synthetic compiler bytes", builder.compiler_artifact_executable(language, artifact))
        return result()
    monkeypatch.setattr(execution, "execute", opaque)
    monkeypatch.setattr(builder.package_execution, "execute", opaque)
    import subprocess
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("Host compiler/executable called"))
    asset = ProblemAsset(contest_id="contest", problem_id="problem", original_filename="original.versioned",
        source_language=language, storage_key="source", mime_type="text/plain", file_size=len(source["source"]),
        sha256=hashlib.sha256(source["source"]).hexdigest())
    header = asset.model_copy(update={"original_filename": "testlib.h", "storage_key": "header"})
    program = builder._prepare_program(tmp_path/"tool", asset, [header])
    assert program.language == language and program.catalog_digest == CATALOG_DIGEST
    assert program.runtime_profile_id == runtime_profile_id(language)
    testcase, answer = tmp_path/"case.in", tmp_path/"case.out"
    testcase.write_bytes(b"19 23\n");answer.write_bytes(b"42\n")
    builder._run_checker(program, 1, testcase, answer)
    assert calls[-1][1]["test-data/0"][0] == b"19 23\n"
    assert calls[-1][1]["test-data/1"][0] == calls[-1][1]["test-data/2"][0] == b"42\n"
    assert calls[-1][0]["cpu_ms"] == int(settings.package_build_timeout_seconds*1000)
    assert ProblemAssetCreateRequest(original_filename="x",storage_key="x",mime_type="text/plain",
        file_size=0,sha256="a"*64,source_language=language).source_language == language


def test_compiler_policy_mirror_has_exact_canonical_provenance():
    from app.services import package_runtime_policy
    path = Path(package_runtime_policy.__file__)
    proof = json.loads(path.with_suffix(".provenance.json").read_text())
    assert hashlib.sha256(path.read_bytes()).hexdigest() == proof["mirror_sha256"]
    reverse = path.read_text().replace('from app.judge_catalog import ', 'from .judge_catalog import ')
    assert hashlib.sha256(reverse.encode()).hexdigest() == proof["source_sha256"]


def test_source_size_hash_and_stale_runtime_fail_before_remote_call(source, monkeypatch, tmp_path):
    monkeypatch.setattr(execution, "execute", lambda *a: pytest.fail("Invalid source dispatched"))
    asset = ProblemAsset(contest_id="contest",problem_id="problem",original_filename="checker.py",
                         storage_key="source",mime_type="text/plain",file_size=16,sha256="0"*64)
    with pytest.raises(builder.PackageBuildError, match="무결성"):
        builder._prepare_program(tmp_path/"bad", asset, [])
    source["source"] = b"x"*(1024**2+1)
    with pytest.raises(builder.PackageBuildError, match="1 MiB"):
        builder._prepare_program(tmp_path/"large", asset, [])
    stale = builder.PreparedProgram("x", ["ignored"], tmp_path, "cpp17", runtime_profile_id("cpp17"), "old")
    with pytest.raises(builder.PackageBuildError, match="runtime_profile_mismatch"):
        builder._run_program(stale, [], "test")


@pytest.mark.parametrize("compile_stage,status,exit_code", [(True,"ok",1),(False,"time-limit",-9),(False,"memory-limit",137),(False,"output-limit",-9)])
def test_compile_and_runtime_failures_are_not_success(monkeypatch, compile_stage, status, exit_code):
    monkeypatch.setattr(execution,"execute",lambda *a: result(status=status,exit_code=exit_code,stderr="bounded failure"))
    with pytest.raises(builder.PackageBuildError,match="bounded failure"):
        builder._execute(builder._configuration("cpp17",["ignored"],compile_stage=compile_stage), {".input":(b"",False)}, "fixture")


def test_transport_uses_contest_bulk_catalog_and_detached_validated_result(monkeypatch):
    monkeypatch.setattr(settings,"core_judge_api_url","http://core.test/api")
    monkeypatch.setattr(settings,"core_judge_token",SecretStr("synthetic-service-token"))
    monkeypatch.setattr(settings,"core_judge_worker_secret",SecretStr("synthetic-relay-secret"))
    operations = []
    def request(self, method, path, payload=None, **kwargs):
        operations.append((method,path,payload))
        if method == "PUT":
            wire = unpack(kwargs["content"])
            assert wire["catalog_id"] == CATALOG_ID and wire["catalog_digest"] == CATALOG_DIGEST
            assert wire["config"]["language_profile_id"] == runtime_profile_id("cpp23")
            return {}
        if method == "POST":
            assert payload["queue"] == "bulk"
            assert payload["assignment"]["task_type"] == "editor-execute-v1"
            assert payload["assignment"]["catalog_digest"] == CATALOG_DIGEST
            return {"status":"completed", "result":None}
        assert path.endswith("/result")
        return {"result": result()}
    from app.workers.core_judge import JudgeClient
    monkeypatch.setattr(JudgeClient,"request",request)
    assert execution.execute(builder._configuration("cpp23",["./program"]), {".input":(b"",False)})["exit_code"] == 0
    assert [method for method,_,_ in operations] == ["PUT","POST","GET"]


def test_failed_creation_cancels_same_operation_and_never_reports_unknown_cleanup(monkeypatch):
    monkeypatch.setattr(settings,"core_judge_api_url","http://core.test/api")
    monkeypatch.setattr(settings,"core_judge_token",SecretStr("synthetic-service-token"))
    monkeypatch.setattr(settings,"core_judge_worker_secret",SecretStr("synthetic-relay-secret"))
    seen = {}
    def request(self,method,path,payload=None,**kwargs):
        if method == "PUT": return {}
        if method == "POST":
            seen["id"] = payload["id"]
            raise ValueError("Synthetic response lost")
        assert method == "DELETE" and path == "/jobs/" + seen["id"]
        seen["cancelled"] = True
        return None
    from app.workers.core_judge import JudgeClient
    monkeypatch.setattr(JudgeClient,"request",request)
    with pytest.raises(execution.AppError) as failure:
        execution.execute(builder._configuration("cpp17",["./program"]),{".input":(b"",False)})
    assert seen["cancelled"] and failure.value.status_code == 503


def test_java_package_entrypoint_and_nested_artifacts_are_preserved(source, monkeypatch, tmp_path):
    source["source"] = b"package judging; public record Check(int x) {}"
    def opaque(config, files):
        assert "Check.java" in files
        assert "--release" in config["command"] and "17" in config["command"]
        return result({"judging/Check.class": b"record", "judging/Check$Nested.class": b"nested"})
    monkeypatch.setattr(execution,"execute",opaque)
    asset = ProblemAsset(contest_id="contest",problem_id="problem",original_filename="checker.java",
        source_language="java17",storage_key="source",mime_type="text/plain",file_size=len(source["source"]),
        sha256=hashlib.sha256(source["source"]).hexdigest())
    program = builder._prepare_program(tmp_path/"tool",asset,[])
    assert program.command[-1] == "judging.Check"
    assert (program.work_dir/"judging/Check$Nested.class").read_bytes() == b"nested"


def test_missing_compiler_artifact_is_not_reported_as_success(source, monkeypatch, tmp_path):
    monkeypatch.setattr(execution,"execute",lambda *a: result())
    asset=ProblemAsset(contest_id="contest",problem_id="problem",original_filename="checker.cpp",
        storage_key="source",mime_type="text/plain",file_size=len(source["source"]),
        sha256=hashlib.sha256(source["source"]).hexdigest())
    with pytest.raises(builder.PackageBuildError,match="산출물"):
        builder._prepare_program(tmp_path/"tool",asset,[])


@pytest.mark.parametrize("language", ACTIVE_LANGUAGES)
def test_verifier_selects_explicit22_languages(language):
    from app.services.testcase_verifier import _latest_required
    asset=ProblemAsset(contest_id="contest",problem_id="problem",original_filename="typed.source",
        source_language=language,storage_key="x",mime_type="text/plain",file_size=0,sha256="a"*64)
    assert _latest_required({"checker":[asset]},"checker",[asset]) is asset


def test_legacy_java_checker_metadata_retains_previous_java8_execution():
    from app.checker_profiles import checker_metadata
    assert checker_metadata("OldChecker.JAVA") == {"source_language":"java8","runtime_profile_id":runtime_profile_id("java8")}


def test_aggregate_file_quota_rejects_before_reading_oversized_data(tmp_path, monkeypatch):
    monkeypatch.setattr(builder,"MAX_FILES_BYTES",4)
    directory=tmp_path/"files";directory.mkdir()
    oversized=directory/"large";oversized.write_bytes(b"12345")
    read=Path.read_bytes
    def guarded(path):
        if path == oversized:
            pytest.fail("Oversized input read before quota check")
        return read(path)
    monkeypatch.setattr(Path,"read_bytes",guarded)
    with pytest.raises(builder.PackageBuildError,match="512 MiB"):
        builder._files(directory)
    program=builder.PreparedProgram("x",["./program"],tmp_path/"empty","cpp17",runtime_profile_id("cpp17"),CATALOG_DIGEST)
    program.work_dir.mkdir()
    with pytest.raises(builder.PackageBuildError,match="512 MiB"):
        builder._run_program(program,[str(oversized)],"test")


def test_requester_context_is_scoped_to_its_operation():
    identifier="12345678-1234-4234-8234-123456789abc"
    assert execution._ACTOR.get() is None
    assert execution.run_as_actor(identifier, execution._ACTOR.get) == identifier
    assert execution._ACTOR.get() is None
    with pytest.raises(ValueError):
        execution.run_as_actor(identifier, lambda: (_ for _ in ()).throw(ValueError("synthetic")))
    assert execution._ACTOR.get() is None


def test_resource_copy_stops_before_writing_past_opaque_aggregate(source,monkeypatch,tmp_path):
    monkeypatch.setattr(builder,"MAX_FILES_BYTES",4)
    asset=ProblemAsset(contest_id="contest",problem_id="problem",original_filename="testlib.h",
        storage_key="header",mime_type="text/plain",file_size=1,sha256="a"*64)
    with pytest.raises(builder.PackageBuildError,match="512 MiB"):
        builder._copy_package_resources(tmp_path,[asset])
    assert (tmp_path/"testlib.h").stat().st_size==0


def test_unconfigured_core_is_transient_failure_not_invalid_source(monkeypatch):
    monkeypatch.setattr(settings,"core_judge_api_url","")
    with pytest.raises(execution.AppError) as failure:
        execution.execute(builder._configuration("cpp17",["./program"]),{".input":(b"",False)})
    assert failure.value.status_code==503
    assert failure.value.code=="package_execution_unavailable"
