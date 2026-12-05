"""Run authenticated Contest package tools in the existing Core opaque runtime."""
import base64
import hashlib
import time
from uuid import UUID, uuid4
from contextvars import ContextVar

import httpx

from app.judge_catalog import CATALOG_CAPABILITY, bundle_profile
from app.services.editor_protocol import FORMAT, pack, validate_result
from app.settings import settings
from app.services.errors import AppError
from app.services import package_operation_cleanup as operations


class PackageExecutionError(ValueError):
    pass


def unavailable(message):
    return AppError(503, "package_execution_unavailable", message)


_ACTOR = ContextVar("package_execution_actor", default=None)


def run_as_actor(account_id, operation, *args):
    try:
        actor = str(UUID(account_id)) if account_id else None
    except (ValueError, TypeError, AttributeError):
        actor = None
    token = _ACTOR.set(actor)
    try:
        return operation(*args)
    finally:
        _ACTOR.reset(token)


def execute(config, files):
    # Core authenticates the Contest service; no Editor credential is copied.
    if not settings.core_judge_enabled:
        raise unavailable("공용 검증 실행이 연결되지 않았습니다. 잠시 후 다시 시도하세요.")
    # Import lazily: the relay itself imports Store/package metadata helpers.
    from app.workers.core_judge import JudgeClient, _tls_verification
    operation = uuid4().hex
    payload = {**bundle_profile(), "format": FORMAT, "operation_id": operation,
               "job_kind": "verify", "runtime": "runtime", "config": config,
               "files": {name: {"base64": base64.b64encode(data).decode("ascii"),
                                "executable": executable}
                         for name, (data, executable) in files.items()}}
    try:
        content = pack(payload)
    except (ValueError, TypeError, KeyError) as error:
        raise PackageExecutionError("검증 실행 자료의 형식·용량·언어 설정을 확인하세요.") from error
    checksum = hashlib.sha256(content).hexdigest()
    try:
        with operations.owned(operation, root=settings.package_operation_root, actor_id=_ACTOR.get()) as intent:
            attempted, done = False, False
            with httpx.Client(verify=_tls_verification(), trust_env=False, follow_redirects=False) as http:
                client = JudgeClient(http)
                if _ACTOR.get():
                    client.headers["X-ZOJ-Actor-Account-Id"] = _ACTOR.get()
                try:
                    client.request("PUT", "/artifacts/" + checksum, content=content, length=len(content))
                    attempted = True
                    task = client.request("POST", "/jobs", payload={"id": operation, "queue": "bulk",
                        "required_capabilities": [CATALOG_CAPABILITY, "editor-execute-v1", "editor-zoj-runtime-v1"],
                        "assignment": {**bundle_profile(), "task_type": "editor-execute-v1",
                            "submission": {"submission_id": operation, "submission_kind": "package_verification"},
                            "input_url": "artifact://" + checksum, "input_sha256": checksum, "runtime": "runtime"}})
                    # Queue delay is separate from the existing program/compile limits.
                    deadline = time.monotonic() + 120 + config["wall_seconds"]
                    while task and task["status"] in {"uploading", "waiting", "preparing", "judging", "running"}:
                        if time.monotonic() >= deadline:
                            raise unavailable("공용 검증 실행의 대기·처리 시간이 초과되었습니다.")
                        time.sleep(0.2)
                        task = client.request("GET", "/jobs/" + operation)
                    if not task or task["status"] != "completed":
                        raise unavailable("공용 검증 실행을 완료하지 못했습니다.")
                    result = task.get("result")
                    if result is None:
                        envelope = client.request("GET", "/jobs/" + operation + "/result", raw=True)
                        result = envelope.get("result") if envelope else None
                    result = validate_result(result, config)
                    done = True
                    intent.finish()
                    return result
                except (PackageExecutionError, AppError):
                    raise
                except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
                    raise unavailable("공용 검증 실행의 연결·결과를 확인하지 못했습니다.") from error
                finally:
                    if not attempted:
                        intent.finish()
                    if attempted and not done:
                        # Unknown cancellation is not reported as successful cleanup.
                        # The Core service/operation ledger prevents a late POST retry
                        # from reviving an operation once cancellation is acknowledged.
                        try:
                            receipt = client.request("DELETE", "/jobs/" + operation)
                        except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
                            raise unavailable("공용 검증 실행의 취소 확인을 완료하지 못했습니다.") from error
                        if not operations.acknowledged(receipt, operation):
                            raise unavailable("공용 검증 실행의 취소 확인을 완료하지 못했습니다.")
                        intent.finish()
    except (OSError, operations.OperationRecoveryError) as error:
        raise unavailable("공용 검증 실행의 복구 기록을 확인하지 못했습니다.") from error
