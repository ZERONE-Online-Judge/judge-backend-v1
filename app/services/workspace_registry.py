"""Recover only explicitly registered, inactive agent workspaces after crashes."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
from uuid import uuid4


RESERVED = {"checker-cache", "objects", "memory-leases", "cpu-leases", ".workspace-registry"}
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,199}")
NONCE = re.compile(r"[a-f0-9]{32}")


class WorkspaceBusy(RuntimeError):
    pass


class WorkspaceRegistry:
    def __init__(self, work_root):
        self.root = Path(work_root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.directory = self.root / ".workspace-registry"
        self.directory.mkdir(mode=0o700, exist_ok=True)
        info = self.directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or self.directory.is_symlink()
                or info.st_uid != os.geteuid() or info.st_mode & 0o022):
            raise RuntimeError("Unsafe workspace registry directory")

    def _path(self, path, kind):
        path = Path(path)
        if (kind not in {"native", "editor"} or path.parent.resolve() != self.root
                or path.name in RESERVED or not NAME.fullmatch(path.name) or path.is_symlink()):
            raise ValueError("Workspace must be an agent-owned immediate child")
        return self.root / path.name

    def _open_lock(self, name):
        descriptor = os.open(self.directory / name,
                             os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
            os.close(descriptor)
            raise RuntimeError("Unsafe workspace registry lock")
        return os.fdopen(descriptor, "a+b")

    @contextmanager
    def _gate(self):
        with self._open_lock("registry.lock") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    @contextmanager
    def instance(self):
        """Fence startup cleanup and registration before another instance."""
        with self._open_lock("agent.lock") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise WorkspaceBusy("An agent already owns this workspace root") from None
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    @staticmethod
    def _lock_name(name):
        return hashlib.sha256(name.encode()).hexdigest() + ".lock"

    @contextmanager
    def lease(self, path, kind):
        """Hold ownership until the caller's workspace cleanup has completed.

        If cleanup fails, leave the marker for the next sweep. One fixed gate
        prevents lock-file unlink/recreation races; path locks never wait.
        """
        path = self._path(path, kind)
        nonce = uuid4().hex
        marker = self.directory / (nonce + ".json")
        lock_name = self._lock_name(path.name)
        lock = None
        try:
            with self._gate():
                lock = self._open_lock(lock_name)
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise WorkspaceBusy("Workspace is already active") from None
                descriptor = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
                with os.fdopen(descriptor, "w") as output:
                    json.dump({"version": 1, "nonce": nonce, "name": path.name, "kind": kind}, output)
                    output.flush()
                    os.fsync(output.fileno())
            yield path
        finally:
            if lock is not None:
                try:
                    with self._gate():
                        if marker.exists() and not path.exists() and not path.is_symlink():
                            marker.unlink()
                            (self.directory / lock_name).unlink(missing_ok=True)
                finally:
                    lock.close()  # SIGKILL also releases this kernel lease.

    def _record(self, marker):
        info = marker.lstat()
        if (marker.suffix != ".json" or not NONCE.fullmatch(marker.stem)
                or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.geteuid() or info.st_size > 1024):
            raise ValueError("Untrusted workspace marker")
        descriptor = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "r") as source:
            value = json.loads(source.read(1025))
        if (set(value) != {"version", "nonce", "name", "kind"} or value["version"] != 1
                or value["nonce"] != marker.stem or not isinstance(value["name"], str)):
            raise ValueError("Invalid workspace marker")
        return self._path(self.root / value["name"], value["kind"])

    def sweep(self, before_remove=None):
        """Remove marked inactive directories; preserve unknown legacy data."""
        result = {"removed": 0, "active": 0, "invalid": 0, "failed": 0}
        with self._gate():
            for marker in self.directory.glob("*.json"):
                try:
                    path = self._record(marker)
                except (OSError, ValueError, TypeError, KeyError):
                    result["invalid"] += 1
                    continue
                lock_name = self._lock_name(path.name)
                with self._open_lock(lock_name) as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        result["active"] += 1
                        continue
                    try:
                        if before_remove is not None and before_remove(path) is not True:
                            result["failed"] += 1
                            continue
                        if path.exists():
                            if path.is_symlink() or not path.is_dir():
                                raise ValueError("Workspace is not a directory")
                            shutil.rmtree(path)
                        marker.unlink()
                        (self.directory / lock_name).unlink(missing_ok=True)
                        result["removed"] += 1
                    except Exception:
                        # External-resource cleanup must fail closed too. Keep
                        # this marker/lease path for a later verified retry.
                        result["failed"] += 1
        return result
