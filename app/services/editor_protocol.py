"""Editor execution wire contract. Vendored identically in the three services."""
import base64
import hashlib
import io
import json
import math
import re
import stat
import zipfile
from app.judge_catalog import (PROFILES, CATALOG_ID, CATALOG_DIGEST, bundle_profile,
    runtime_profile_id, assert_assignment_profile, profile_for_language)
from pathlib import Path
from .zip_safety import preflight_zip

PROTOCOL = "editor-execute-v1"
FORMAT = "zoj-editor-execute-v1"
MAX_FILES_BYTES = 512 * 1024**2
MAX_WIRE_BYTES = 768 * 1024**2
KINDS = {"prepare", "verify", "validator-tests", "checker-tests", "stress", "package", "render"}
STATUSES = {"ok", "time-limit", "memory-limit", "wall-limit", "output-limit"}


MAX_COMPILER_FILE_BYTES = 32*1024**2
MAX_COMPILER_DIRECTORY_BYTES = 128*1024**2

def compiler_artifact_allowed(language, name):
    profile = profile_for_language(language)
    path = Path(name)
    if path.is_absolute() or any(p in {"", ".", ".."} for p in name.split("/")):
        return False
    kind = profile["artifact"]
    if kind == "executable": return name == "program"
    if kind == "classes": return name.endswith(".class")
    if kind == "jar": return name == "program.jar"
    if kind == "javascript": return name.endswith(".js")
    if kind == "directory":
        return name.startswith("published/") and (path.name in {"Main", "createdump"} or path.suffix in {".dll", ".so", ".json", ".dat", ".pdb", ".txt"} or ".so." in path.name)
    return False


def compiler_artifact_budget(language):
    return MAX_COMPILER_DIRECTORY_BYTES if profile_for_language(language)["artifact"] == "directory" else MAX_COMPILER_FILE_BYTES


def path(value):
    if not isinstance(value, str) or not value or len(value) > 1024 or "\\" in value or any(ord(c) < 32 for c in value):
        raise ValueError("Invalid execution path")
    parts = value.split("/")
    if value.startswith("/") or any(p in {"", ".", ".."} for p in parts) or any(p.startswith(".") for p in parts):
        if value != ".input":
            raise ValueError("Unsafe execution path")
    return value


def number(value, lower, upper, integer=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not lower <= value <= upper or (integer and not isinstance(value, int)):
        raise ValueError("Invalid execution limit or metric")
    return value


def command(value):
    if not isinstance(value, list) or not 1 <= len(value) <= 128 or not value[0] or any(not isinstance(v, str) or len(v) > 4096 or "\x00" in v for v in value):
        raise ValueError("Invalid execution command")
    return value


def config(value):
    required = {"command", "cpu_ms", "memory_mb", "output_bytes", "wall_seconds", "output_file", "compile_language", "export_files"}
    optional = {"interactive", "interactor_command", "environment", "language_profile_id", "interactor_profile_id"}
    if not isinstance(value, dict) or not required <= value.keys() or value.keys() - required - optional:
        raise ValueError("Invalid execution configuration")
    command(value["command"])
    number(value["cpu_ms"], 1, 120000 if value["compile_language"] is not None else 60000, True)
    number(value["memory_mb"], 4, 4096, True)
    number(value["output_bytes"], 1, MAX_FILES_BYTES, True)
    number(value["wall_seconds"], 0.01, 600)
    if value["compile_language"] is not None and value["compile_language"] not in PROFILES:
        raise ValueError("Invalid compiler language")
    profiles = {profile["profile_id"] for profile in PROFILES.values()}
    for name in ("language_profile_id", "interactor_profile_id"):
        if name in value and value[name] not in profiles:
            raise ValueError("runtime_profile_mismatch")
    if value["compile_language"] is not None and value.get("language_profile_id") != runtime_profile_id(value["compile_language"]):
        raise ValueError("runtime_profile_mismatch")
    if "environment" in value:
        allowed_env = {"PATH", "LANG", "HOME", "TMPDIR", "JAVA_HOME", "DOTNET_ROOT", "DOTNET_CLI_TELEMETRY_OPTOUT",
                       "DOTNET_SKIP_FIRST_TIME_EXPERIENCE", "DOTNET_NOLOGO", "NUGET_PACKAGES", "GOPROXY", "GOSUMDB",
                       "GOTOOLCHAIN", "GO111MODULE", "GOCACHE", "GOTMPDIR", "GOCACHEPROG",
                       "DOTNET_HOST_PATH", "UseSharedCompilation", "DOTNET_EnableDiagnostics", "XDG_CONFIG_HOME"}
        env = value["environment"]
        if not isinstance(env, dict) or env.keys() - allowed_env or any(not isinstance(v, str) or len(v)>8192 or "\x00" in v for v in env.values()):
            raise ValueError("Invalid runtime environment")
    if value["output_file"] != "stdout":
        path(value["output_file"])
    if not isinstance(value["export_files"], list) or len(value["export_files"]) > 10:
        raise ValueError("Invalid export list")
    for name in value["export_files"]:
        path(name)
    if "interactive" in value and not isinstance(value["interactive"], bool):
        raise ValueError("Invalid interactive mode")
    if value.get("interactive"):
        command(value.get("interactor_command"))
    elif "interactor_command" in value:
        raise ValueError("Interactor requires interactive mode")
    return value


def encoded(value, limit):
    if not isinstance(value, str) or len(value) > (limit + 2) // 3 * 4:
        raise ValueError("Encoded file exceeds limit")
    content = base64.b64decode(value, validate=True)
    if len(content) > limit:
        raise ValueError("File exceeds limit")
    return content


def validate_payload(value):
    if not isinstance(value, dict) or set(value) != {"format", "operation_id", "job_kind", "runtime", "config", "files", "catalog_id", "catalog_digest", "runtime_profile_id"}:
        raise ValueError("Invalid execution payload")
    if value["format"] != FORMAT or not re.fullmatch(r"[a-f0-9]{32}", value["operation_id"]) or value["job_kind"] not in KINDS or value["runtime"] not in {"runtime", "renderer"}:
        raise ValueError("Unsupported execution request")
    assert_assignment_profile(value)
    if value["runtime_profile_id"] != bundle_profile("editor-" + value["runtime"] + "-v2")["runtime_profile_id"]:
        raise ValueError("runtime_profile_mismatch")
    config(value["config"])
    files = value["files"]
    if not isinstance(files, dict) or not 1 <= len(files) <= 2000:
        raise ValueError("Invalid execution files")
    total = 0
    for name, entry in files.items():
        path(name)
        if not isinstance(entry, dict) or set(entry) != {"base64", "executable"} or not isinstance(entry["executable"], bool):
            raise ValueError("Invalid file entry")
        total += len(encoded(entry["base64"], MAX_FILES_BYTES))
        if total > MAX_FILES_BYTES:
            raise ValueError("Execution files exceed 512MiB")
    if ".input" not in files:
        raise ValueError("Missing standard input")
    return value


def pack(value):
    validate_payload(value)
    blobs, files = {}, {}
    for name, entry in value["files"].items():
        content = encoded(entry["base64"], MAX_FILES_BYTES)
        sha = hashlib.sha256(content).hexdigest()
        blobs[sha] = content
        files[name] = {"sha256": sha, "executable": entry["executable"]}
    manifest = {**value, "files": files}
    target = io.BytesIO()
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest, sort_keys=True, separators=(",", ":")))
        for sha, content in sorted(blobs.items()):
            archive.writestr("blobs/" + sha, content)
    return target.getvalue()


def unpack(content):
    if len(content) > MAX_WIRE_BYTES:
        raise ValueError("Execution archive exceeds limit")
    preflight_zip(io.BytesIO(content), max_entries=2001, max_directory_bytes=2001*512)
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        entries = archive.infolist()
        if len(entries) > 2001 or len({e.filename for e in entries}) != len(entries) or sum(e.file_size for e in entries) > MAX_FILES_BYTES + 2 * 1024**2:
            raise ValueError("Invalid archive size or entries")
        for entry in entries:
            mode = stat.S_IFMT(entry.external_attr >> 16)
            if entry.flag_bits & 1 or mode not in {0, stat.S_IFREG} or (entry.filename != "manifest.json" and not re.fullmatch(r"blobs/[a-f0-9]{64}", entry.filename)):
                raise ValueError("Unsafe archive entry")
        if archive.getinfo("manifest.json").file_size > 2 * 1024**2:
            raise ValueError("Manifest exceeds limit")
        value = json.loads(archive.read("manifest.json"))
        hashes = set()
        files = {}
        for name, entry in value["files"].items():
            if set(entry) != {"sha256", "executable"} or not re.fullmatch(r"[a-f0-9]{64}", entry["sha256"]):
                raise ValueError("Invalid file reference")
            sha = entry["sha256"]
            data = archive.read("blobs/" + sha)
            if hashlib.sha256(data).hexdigest() != sha:
                raise ValueError("File integrity mismatch")
            hashes.add("blobs/" + sha)
            files[name] = {"base64": base64.b64encode(data).decode(), "executable": entry["executable"]}
        if {e.filename for e in entries} != {"manifest.json", *hashes}:
            raise ValueError("Unexpected archive contents")
        return validate_payload({**value, "files": files})


def validate_result(value, limits):
    allowed = {"status", "exit_code", "cpu_ms", "wall_ms", "memory_kb", "stopped_by_interactor", "interactor_exit_code", "interactor_log", "stderr", "output_base64", "artifacts", "metrics_available"}
    if not isinstance(value, dict) or set(value) - allowed or value.get("status") not in STATUSES:
        raise ValueError("Invalid sandbox result")
    for metric in ("cpu_ms", "wall_ms", "memory_kb"):
        if value.get(metric) is not None:
            number(value[metric], 0, 10**12)
    number(value["exit_code"], -65536, 65536, True)
    for key in ["stderr", "interactor_log"]:
        if key in value and (not isinstance(value[key], str) or len(value[key]) > 32768):
            raise ValueError("Execution log exceeds limit")
    encoded(value.get("output_base64", ""), limits["output_bytes"])
    artifacts = value.get("artifacts", {})
    if not isinstance(artifacts, dict) or len(artifacts) > 2000:
        raise ValueError("Invalid artifacts")
    total = 0
    language = limits["compile_language"]
    for name, content in artifacts.items():
        path(name)
        compiler_artifact = language is not None and compiler_artifact_allowed(language, name)
        if not compiler_artifact and name not in limits["export_files"]:
            raise ValueError("Unexpected execution artifact")
        total += len(encoded(content, 32 * 1024**2))
        if total > (compiler_artifact_budget(language) if language is not None else 32*1024**2):
            raise ValueError("Artifacts exceed limit")
    return value
