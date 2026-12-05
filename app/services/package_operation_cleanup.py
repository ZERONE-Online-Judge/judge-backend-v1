"""Recover only marked, inactive Contest package-tool operations after a crash."""
from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import re
import stat
import time
from uuid import UUID

import httpx

from app.judge_catalog import CATALOG_ID, CATALOG_DIGEST
from app.settings import settings
from app.services.workspace_registry import WorkspaceRegistry

logger = logging.getLogger(__name__)
INTENT = "intent.json"
OPERATION = re.compile(r"[a-f0-9]{32}")
MAX_INTENT_BYTES = 2048


class OperationRecoveryError(RuntimeError):
    pass


def _sync(directory):
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _actor(value):
    try:
        return str(UUID(value)) if value else None
    except (ValueError, TypeError, AttributeError):
        raise OperationRecoveryError("Invalid package operation owner") from None


def _read(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_nlink != 1 or info.st_mode & 0o777 != 0o600
            or info.st_size > MAX_INTENT_BYTES):
        raise OperationRecoveryError("Unsafe package operation intent")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor) as source:
        value = json.loads(source.read(MAX_INTENT_BYTES + 1))
    if (not isinstance(value, dict)
            or set(value) != {"version", "operation_id", "service", "kind", "catalog_id", "catalog_digest", "actor_id"}
            or value["version"] != 1 or value["service"] != "contest" or value["kind"] != "package_verification"
            or not isinstance(value["operation_id"], str) or not OPERATION.fullmatch(value["operation_id"])
            or path.parent.name != "package-" + value["operation_id"]
            or not isinstance(value["catalog_id"], str) or not 1 <= len(value["catalog_id"]) <= 100
            or not isinstance(value["catalog_digest"], str) or not re.fullmatch(r"[a-f0-9]{64}", value["catalog_digest"])
            or _actor(value["actor_id"]) != value["actor_id"]):
        raise OperationRecoveryError("Invalid package operation intent")
    return value


def _expected_directory(path):
    if path.is_symlink() or not path.is_dir():
        raise OperationRecoveryError("Unsafe package operation directory")
    # A package operation contains metadata only. Unknown files are preserved,
    # never swept as if they were uploaded sources or ordinary workspaces.
    names = []
    for child in path.iterdir():
        names.append(child.name)
        if len(names) > 1:
            break
    if names != [INTENT]:
        raise OperationRecoveryError("Unexpected package operation files")


class OwnedOperation:
    def __init__(self, path):
        self.path = path

    def finish(self):
        _expected_directory(self.path)
        _read(self.path / INTENT)
        (self.path / INTENT).unlink()
        self.path.rmdir()
        _sync(self.path.parent)


@contextmanager
def owned(operation, *, root=None, actor_id=None):
    if not isinstance(operation, str) or not OPERATION.fullmatch(operation):
        raise OperationRecoveryError("Invalid package operation ID")
    registry = WorkspaceRegistry(root or settings.package_operation_root)
    path = registry.root / ("package-" + operation)
    with registry.lease(path, "editor"):
        path.mkdir(mode=0o700)
        value = {"version": 1, "operation_id": operation, "service": "contest", "kind": "package_verification",
                 "catalog_id": CATALOG_ID, "catalog_digest": CATALOG_DIGEST, "actor_id": _actor(actor_id)}
        descriptor = os.open(path / INTENT, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "w") as output:
            json.dump(value, output)
            output.flush()
            os.fsync(output.fileno())
        _sync(path)
        _sync(registry.directory)
        _sync(registry.root)
        yield OwnedOperation(path)


def acknowledged(receipt, operation):
    return (isinstance(receipt, dict) and receipt.get("id") == operation and receipt.get("service") == "contest"
            and receipt.get("status") in {"cancelled", "completed", "failed"})


class _RecoveryHTTP(httpx.Client):
    def request(self, *args, **kwargs):
        # JudgeClient has a longer interactive-API timeout. Recovery is a
        # separate best-effort pass; any uncertain response keeps its intent.
        kwargs["timeout"] = httpx.Timeout(2, connect=1)
        return super().request(*args, **kwargs)


def cancel(operation, actor_id=None):
    if not settings.core_judge_enabled:
        raise OperationRecoveryError("Core package cancellation is unavailable")
    from app.workers.core_judge import JudgeClient, _tls_verification
    with _RecoveryHTTP(verify=_tls_verification(), trust_env=False, follow_redirects=False) as http:
        client = JudgeClient(http)
        if actor_id:
            client.headers["X-ZOJ-Actor-Account-Id"] = _actor(actor_id)
        return client.request("DELETE", "/jobs/" + operation)


def recover(root=None, *, max_cancellations=4, max_seconds=6):
    """Run a bounded remote cancellation pass; active leases remain untouched."""
    root = Path(root or settings.package_operation_root)
    if not root.exists():
        return {"removed": 0, "active": 0, "invalid": 0, "failed": 0, "deferred": 0}
    registry = WorkspaceRegistry(root)
    attempted, deferred = 0, 0
    deadline = time.monotonic() + max_seconds
    def before_remove(path):
        nonlocal attempted, deferred
        try:
            if not re.fullmatch(r"package-[a-f0-9]{32}", path.name):
                return False
            if not path.exists() and not path.is_symlink():
                return True  # The owner died before mkdir or after verified cleanup.
            if path.is_dir() and not path.is_symlink() and not any(path.iterdir()):
                return True  # No persisted intent => no POST was permitted.
            _expected_directory(path)
            value = _read(path / INTENT)
            if attempted >= max_cancellations or time.monotonic() >= deadline:
                deferred += 1
                return False
            attempted += 1
            return acknowledged(cancel(value["operation_id"], value["actor_id"]), value["operation_id"])
        except Exception as error:
            logger.warning("Package operation recovery deferred: %s", type(error).__name__)
            return False
    result = registry.sweep(before_remove=before_remove)
    result["failed"] -= deferred
    result["deferred"] = deferred
    return result
