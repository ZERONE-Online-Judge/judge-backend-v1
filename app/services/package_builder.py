from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re

from app.models import ProblemAsset
from app.services.storage import object_storage
from app.settings import settings
from app.checker_profiles import checker_metadata
from app.judge_catalog import CATALOG_DIGEST, profile_for_language, runtime_profile_id
from app.source_limits import MAX_SOURCE_BYTES
from app.services import package_execution
from app.services.editor_protocol import path as execution_path, encoded, MAX_FILES_BYTES
from app.services.package_runtime_policy import (
    compilation_plan, prepare_compiler_files, execution_environment,
    with_runtime_limits, compiler_artifact_executable,
)
import base64
import hashlib
import math


@dataclass
class PreparedProgram:
    name: str
    command: list[str]
    work_dir: Path
    language: str
    runtime_profile_id: str
    catalog_digest: str


class PackageBuildError(ValueError):
    pass


PACKAGE_ROLES = {
    "checker",
    "interactor",
    "validator",
    "package-resource",
}


def is_editor_source_asset(asset: ProblemAsset) -> bool:
    """Reserved Editor archive members contain private source and test metadata."""
    return asset.original_filename == "editor-project.json" or bool(
        re.fullmatch(r"blob-[a-f0-9]{64}\.bin", asset.original_filename)
    )


def package_role(asset: ProblemAsset) -> str | None:
    if is_editor_source_asset(asset):
        return None
    for role in PACKAGE_ROLES:
        if (
            f"/package-files/{role}/" in asset.storage_key
            or f"/support/{role}/" in asset.storage_key
        ):
            return role
    return None


def testlib_header_assets(assets: list[ProblemAsset]) -> list[ProblemAsset]:
    return [asset for asset in assets if Path(asset.original_filename.replace("\\", "/")).name.lower() == "testlib.h"]


def required_package_resources(assets: list[ProblemAsset]) -> list[ProblemAsset]:
    headers = testlib_header_assets(assets)
    if not headers:
        raise PackageBuildError("testlib.h package-resource file is required.")
    resources = [asset for asset in assets if package_role(asset) == "package-resource"]
    known = {asset.asset_id for asset in resources}
    # Keep the existing filename fallback even when custom resources are present.
    resources.extend(asset for asset in headers if asset.asset_id not in known)
    return resources


def _configuration(language, command, *, compile_stage=False):
    seconds = 180 if compile_stage else settings.package_build_timeout_seconds
    return {"command": command, "cpu_ms": 120000 if compile_stage else max(1, math.ceil(seconds*1000)),
            "memory_mb": 2048 if compile_stage else 1024,
            "output_bytes": 128*1024**2, "wall_seconds": seconds,
            "output_file": "stdout", "compile_language": language if compile_stage else None,
            "export_files": [], "environment": execution_environment(language, "/work/run"),
            "language_profile_id": runtime_profile_id(language)}


def _execute(config, files, label):
    try:
        result = package_execution.execute(config, files)
    except package_execution.PackageExecutionError as error:
        raise PackageBuildError(str(error)) from error
    if result["status"] != "ok" or result["exit_code"] != 0:
        message = result.get("stderr") or encoded(result.get("output_base64", ""), config["output_bytes"])[-4000:].decode("utf-8", "replace")
        raise PackageBuildError(f"{label} failed ({result['status']}): {message[-4000:]}")
    return result


def _files(directory, language=None):
    files = {}
    total = 0
    for file in directory.rglob("*"):
        if file.is_symlink():
            raise PackageBuildError("검증 실행 자료에 심볼릭 링크를 사용할 수 없습니다.")
        if file.is_file():
            name = execution_path(file.relative_to(directory).as_posix())
            total += file.stat().st_size
            if total > MAX_FILES_BYTES:
                raise PackageBuildError("검증 실행 자료는 합계 512 MiB 이하여야 합니다.")
            files[name] = (file.read_bytes(), bool(language and compiler_artifact_executable(language, name)))
    return files


def _prepare_program(work_dir: Path, asset: ProblemAsset, resources: list[ProblemAsset]) -> PreparedProgram:
    try:
        language = checker_metadata(asset.original_filename, asset.source_language)["source_language"]
    except ValueError as error:
        raise PackageBuildError(str(error)) from error
    profile = profile_for_language(language)
    # Read only a bounded executable source; resources keep their existing
    # independent file/aggregate quotas and raw bytes.
    with object_storage.open_reader(asset.storage_key) as stream:
        raw = stream.read(MAX_SOURCE_BYTES + 1)
    if len(raw) > MAX_SOURCE_BYTES:
        raise PackageBuildError("소스 코드는 UTF-8 기준 1 MiB 이하만 실행할 수 있습니다.")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise PackageBuildError("검증 소스는 UTF-8로 저장해 주세요.") from error
    if hashlib.sha256(raw).hexdigest() != asset.sha256:
        raise PackageBuildError("검증 소스 파일의 무결성을 확인할 수 없습니다.")
    work_dir.mkdir(parents=True, exist_ok=True)
    _copy_package_resources(work_dir, resources)
    name, entrypoint = profile["sourceName"], "Main"
    if profile["artifact"] == "classes":
        match = re.search(r"public\s+(?:(?:final|abstract|sealed|non-sealed)\s+)*(?:class|record|enum|interface)\s+([A-Za-z_][A-Za-z0-9_]*)", text)
        classname = match.group(1) if match else "Main"
        name = classname + ".java"
        package = re.search(r"^\s*package\s+([A-Za-z_][A-Za-z0-9_.]*)\s*;", text, re.M)
        entrypoint = (package.group(1)+"." if package else "")+classname
    (work_dir/name).write_bytes(raw)
    prepare_compiler_files(compilation_plan(language, work_dir, source_name=name, entrypoint=entrypoint))
    plan = compilation_plan(language, Path("."), source_name=name, entrypoint=entrypoint)
    command = list(plan.compile)
    if profile["artifact"] == "classes":
        command += ["-d", "."]
    if command:
        files = _files(work_dir)
        files[".input"] = (b"", False)
        result = _execute(_configuration(language, command, compile_stage=True), files, asset.original_filename+" compile")
        required = {"executable": "program", "classes": entrypoint.replace(".", "/")+".class",
                    "jar": "program.jar", "javascript": str(Path(name).with_suffix(".js")),
                    "directory": "published/Main"}.get(profile["artifact"])
        if required and required not in result.get("artifacts", {}):
            raise PackageBuildError("검증 소스의 컴파일 산출물을 확인할 수 없습니다.")
        for name, content in result.get("artifacts", {}).items():
            target = work_dir/execution_path(name)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(encoded(content, 32*1024**2))
    return PreparedProgram(asset.original_filename, list(plan.run), work_dir, language,
                           plan.profile_id, CATALOG_DIGEST)


def _copy_package_resources(work_dir: Path, resources: list[ProblemAsset]) -> None:
    total = sum(path.stat().st_size for path in work_dir.iterdir() if path.is_file())
    for resource in resources:
        resource_name = Path(resource.original_filename.replace("\\", "/")).name
        if not resource_name:
            continue
        execution_path(resource_name)
        target = work_dir/resource_name
        if not target.exists():
            with object_storage.open_reader(resource.storage_key) as source, target.open("wb") as destination:
                while chunk := source.read(1024**2):
                    total += len(chunk)
                    if total > MAX_FILES_BYTES:
                        raise PackageBuildError("검증 실행 자료는 합계 512 MiB 이하여야 합니다.")
                    destination.write(chunk)


def _run_program(program: PreparedProgram, args: list[str], label: str, *, input_path: Path | None = None) -> None:
    if program.catalog_digest != CATALOG_DIGEST or program.runtime_profile_id != runtime_profile_id(program.language):
        raise PackageBuildError("runtime_profile_mismatch")
    files = _files(program.work_dir, program.language)
    command = with_runtime_limits(program.command, 1024)
    total = sum(len(content) for content, _ in files.values())
    def add_input(name, path):
        nonlocal total
        size = path.stat().st_size if path else 0
        if total + size > MAX_FILES_BYTES:
            raise PackageBuildError("검증 실행 자료는 합계 512 MiB 이하여야 합니다.")
        total += size
        files[name] = (path.read_bytes() if path else b"", False)
    for index, argument in enumerate(args):
        path = Path(argument)
        if path.is_file():
            name = f"test-data/{index}"
            add_input(name, path)
            command.append(name)
        else:
            command.append(argument)
    add_input(".input", input_path)
    _execute(_configuration(program.language, command), files, label)


def _run_checker(checker: PreparedProgram, order: int, input_path: Path, expected_path: Path) -> None:
    # The self-check compares the known answer as both participant and expected
    # output. Keep separate argv entries, matching the previous testlib contract.
    _run_program(checker, [str(input_path), str(expected_path), str(expected_path)], f"checker test {order}")
