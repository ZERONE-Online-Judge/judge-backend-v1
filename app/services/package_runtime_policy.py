"""ZOJ immutable catalog runtime policy. Memory is the entire sandbox budget in MiB."""
import hashlib
import json
import subprocess
import os
import re
import html
import ast
from contextlib import contextmanager
from pathlib import Path
from dataclasses import dataclass
from app.judge_catalog import CATALOG_ID, CATALOG_DIGEST, PROFILES, TOOLS, profile_for_language, assert_assignment_profile, bundle_profile

POLICY = CATALOG_ID
GO_CONFIG_HOME = "/opt/zoj/toolchains/go-config"
JAVA = TOOLS["java21"]
JAVAC = TOOLS["javac21"]
PYTHON = TOOLS["python311"]


def verify_go_cache_helper(installed=None):
    target = Path(installed or "/usr/local/lib/zoj-go-cache-prog.py")
    source = Path(__file__).with_name("go_cache_prog.py")
    if (not target.is_file() or target.is_symlink() or not target.stat().st_mode & 0o004
            or hashlib.sha256(target.read_bytes()).digest() != hashlib.sha256(source.read_bytes()).digest()):
        raise RuntimeError("Installed private Go cache helper does not match this executor")


def verify_go_telemetry_config(config_home=GO_CONFIG_HOME):
    mode = Path(config_home) / "go" / "telemetry" / "mode"
    if (not mode.is_file() or mode.is_symlink() or not mode.stat().st_mode & 0o004
            or not re.fullmatch(r"off(?: \d{4}-\d{2}-\d{2})?\s*", mode.read_text(encoding="ascii"))):
        raise RuntimeError("Pinned Go telemetry configuration must be officially off")


def runtime_fingerprint():
    verify_go_cache_helper()
    verify_go_telemetry_config()
    versions = []
    for name, executable in sorted(TOOLS.items()):
        option = "version" if name == "go" else "-version" if name.startswith(("java", "kotlin")) else "--version"
        language = next((p["id"] for p in PROFILES.values() if p["compiler"] == name), "cpp23")
        result = subprocess.run([executable, option], capture_output=True, text=True, check=True, timeout=30,
                                env={**os.environ, **execution_environment(language, "/tmp")})
        output = result.stdout + result.stderr
        profile = PROFILES.get(name) or next((p for p in PROFILES.values() if p["compiler"] == name), None)
        if profile:
            expected = re.search(r"\d+\.\d+(?:\.\d+){0,2}", profile["version"])
            if expected and not re.search(r"(?<![0-9.])" + re.escape(expected.group()) + r"(?![0-9.])", output):
                raise RuntimeError("Installed tool version does not match catalog: " + name)
        elif name == "kotlinJava":
            expected = re.search(r"8u(\d+)-b(\d+)", PROFILES["kotlin"]["version"])
            if not expected or ("1.8.0_" + expected.group(1)) not in output:
                raise RuntimeError("Kotlin JDK8 does not match catalog")
        versions.append([name, executable, result.stdout.strip(), result.stderr.strip()])
    root = Path(__file__).parent
    sources = {name: hashlib.sha256((root/name).read_bytes()).hexdigest()
               for name in ("executor.py", "taskfs.py", "taskfs_native.py", "taskfs_docker.py", "checker_cache.py", "memory_pool.py", "workspace_registry.py", "cpu_pool.py", "main.py", "zip_safety.py", "runtime_policy.py", "editor_executor.py", "settings.py", "go_cache_prog.py", "judge_catalog.py", "editor_protocol.py") if (root/name).is_file()}
    taskfs_policy = {"mapping_version": "native-taskfs-alias-v1", "disk_bytes": 4*1024**3,
                     "disk_inodes": 65536, "recovery_reserve_bytes": 2*1024**3,
                     "trusted_extra_bytes": {"compile": 4*1024**3, "runtime": 1024**3, "opaque": 3*1024**3},
                     "native_tmp": "finite-disk", "native_shm": "ram-half-guest"}
    return hashlib.sha256(json.dumps([CATALOG_DIGEST, jvm_options(256), versions, sources, taskfs_policy], sort_keys=True).encode()).hexdigest()



def jvm_heap_mb(memory_mb):
    reserve = min((memory_mb + 1) // 2, max(64, (memory_mb + 3) // 4))
    return max(1, memory_mb - reserve)


def jvm_options(memory_mb):
    heap = jvm_heap_mb(memory_mb)
    return ["-Dfile.encoding=UTF-8", "-XX:ActiveProcessorCount=1",
            "-XX:+UseSerialGC", "-Xss512m", f"-Xms{min(32, heap)}m", f"-Xmx{heap}m"]


def with_runtime_limits(command, memory_mb):
    """Replace resource flags, including flags retained in cached programs."""
    if not command or command[0].rsplit("/", 1)[-1] != "java":
        return list(command)
    old_flags = ("-Xmx", "-Xms", "-Xss", "-XX:ActiveProcessorCount=",
                 "-XX:ReservedCodeCacheSize=", "-XX:CompressedClassSpaceSize=",
                 "-XX:MaxMetaspaceSize=", "-Dfile.encoding=")
    args = [arg for arg in command[1:] if not arg.startswith(old_flags)
            and arg not in {"-XX:+UseSerialGC", "-XX:+UseParallelGC", "-XX:+UseG1GC"}]
    return [command[0], *jvm_options(memory_mb), *args]


MAX_COMPILER_FILE_BYTES = 32 * 1024**2
MAX_COMPILER_DIRECTORY_BYTES = 128 * 1024**2


@dataclass(frozen=True)
class CompilationPlan:
    language: str
    source: Path
    compile: list[str]
    run: list[str]
    environment: dict[str, str]
    artifact: str
    output: Path
    output_dir: Path
    profile_id: str
    timeout_seconds: int


def execution_environment(language, workdir):
    profile = profile_for_language(language)
    tools = sorted({str(Path(value).parent) for value in TOOLS.values()})
    env = {"PATH": ":".join([*tools, "/usr/local/bin", "/usr/bin", "/bin"]),
           "LANG": "C.UTF-8", "HOME": str(workdir), "TMPDIR": str(workdir)}
    env.update(profile.get("env", {}))
    if profile["compiler"] == "go":
        env.update(GOPROXY="off", GOSUMDB="off", GOTOOLCHAIN="local", GO111MODULE="off",
                   GOCACHE=str(Path(workdir)/".go-cache"), GOTMPDIR=str(workdir),
                   XDG_CONFIG_HOME=GO_CONFIG_HOME,
                   GOCACHEPROG=PYTHON+" /usr/local/lib/zoj-go-cache-prog.py")
    if profile["artifact"] == "directory":
        env.update(DOTNET_ROOT=str(Path(TOOLS["dotnet"]).parent), DOTNET_CLI_TELEMETRY_OPTOUT="1",
                   DOTNET_SKIP_FIRST_TIME_EXPERIENCE="1", DOTNET_NOLOGO="1",
                   NUGET_PACKAGES="/opt/zoj/toolchains/nuget-packages",
                   DOTNET_HOST_PATH=TOOLS["dotnet"], UseSharedCompilation="false", DOTNET_EnableDiagnostics="0")
    return env


def compilation_plan(language, workdir, *, source_name=None, output_name="program", entrypoint="Main"):
    profile = profile_for_language(language)
    workdir = Path(workdir)
    source = workdir/(source_name or profile["sourceName"])
    output, output_dir = workdir/output_name, workdir/"published"
    values = {"source": str(source), "output": str(output), "workdir": str(workdir), "entrypoint": entrypoint,
              "javascript": str(source.with_suffix(".js")), "project": str(workdir/"Main.csproj"),
              "output_dir": str(output_dir)}
    def expand(template):
        result = []
        for arg in template:
            if arg == "{jvm_options}":
                result.extend(jvm_options(1024))
            elif "r'{source}'" in arg:
                # User-selected names remain data, including apostrophes.
                result.append(arg.replace("r'{source}'", repr(str(source))))
            else:
                result.append(arg.format_map(values))
        return result
    compile_command = expand(profile["compile"])
    if profile["artifact"] in {"classes", "jar"} and compile_command:
        compile_command[1:1] = ["-J" + arg for arg in jvm_options(2048)]
    run = expand(profile["run"])
    if profile["artifact"] == "executable" and run and "/" not in run[0]:
        run[0] = "./" + run[0]
    return CompilationPlan(language, source, compile_command, run,
                           execution_environment(language, workdir), profile["artifact"], output, output_dir,
                           profile["profile_id"], profile["compileTimeoutSeconds"])


def prepare_compiler_files(plan):
    if plan.artifact != "directory":
        return
    source = html.escape(plan.source.name, quote=True)
    (plan.source.parent/"Main.csproj").write_text(
        '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><OutputType>Exe</OutputType>'
        '<TargetFramework>net6.0</TargetFramework><LangVersion>10.0</LangVersion><AssemblyName>Main</AssemblyName>'
        '<RuntimeFrameworkVersion>6.0.1</RuntimeFrameworkVersion>'
        '<EnableDefaultCompileItems>false</EnableDefaultCompileItems>'
        '<ImplicitUsings>enable</ImplicitUsings><Nullable>enable</Nullable>'
        '<TargetLatestRuntimePatch>false</TargetLatestRuntimePatch>'
        '<RestoreSources>/opt/zoj/toolchains/nuget-offline</RestoreSources>'
        '</PropertyGroup><ItemGroup><Compile Include="'+source+'"/></ItemGroup></Project>', encoding="utf-8")
    (plan.source.parent/"NuGet.Config").write_text(
        '<configuration><packageSources><clear/><add key="offline" '
        'value="/opt/zoj/toolchains/nuget-offline"/></packageSources></configuration>', encoding="utf-8")


def compiler_artifact_executable(language, name):
    return name == "program" or profile_for_language(language)["artifact"] == "directory" and name == "published/Main"


try:
    from .editor_protocol import compiler_artifact_allowed, compiler_artifact_budget
except ModuleNotFoundError as error:
    if error.name != __package__ + ".editor_protocol":
        raise
    from .execution_protocol import compiler_artifact_allowed, compiler_artifact_budget


def python_bytecode_ready(language, folder, source_name=None):
    """BOJ's py_compile command returns zero on a syntax error by default.

    Preserve its command exactly, but require its actual output before treating
    preparation as successful. JavaScript has no compile step and is excluded.
    """
    profile = profile_for_language(language)
    if profile["compiler"] not in {"python311", "python313", "python314", "pypy3"}:
        return True
    source = Path(source_name or profile["sourceName"])
    return any(path.is_file() and not path.is_symlink()
               for path in (Path(folder)/source.parent/"__pycache__").glob(source.stem+".*.pyc"))


def python_compilation_source(command):
    """Read the source argument as syntax, never evaluate compiler input."""
    if not command: return None
    try:
        tree = ast.parse(command[-1])
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "compile" and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                return node.args[0].value
    except (SyntaxError, TypeError):
        pass
    return None


@contextmanager
def compiler_workspace(plan):
    """Resolve the exact offline TS node types without altering BOJ argv."""
    link = None
    if plan.language == "typescript":
        link = plan.source.parent/"node_modules"
        modules = Path(TOOLS["node"]).parent.parent/"lib/node_modules"
        if link.exists() or link.is_symlink() or not modules.is_dir():
            raise RuntimeError("TypeScript offline module directory is unavailable")
        link.symlink_to(modules, target_is_directory=True)
    try:
        yield
    finally:
        if link is not None:
            link.unlink(missing_ok=True)


def assert_supervisor_profile(payload, role="runtime"):
    assert_assignment_profile(payload)
    if payload["runtime_profile_id"] != bundle_profile("editor-" + role + "-v2")["runtime_profile_id"]:
        raise ValueError("runtime_profile_mismatch")
