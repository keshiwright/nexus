"""Exclusive local workflow ownership and serialized state updates."""

import json
import math
import os
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .models import timestamp, validate_task_id
from .state_store import _local_path


@contextmanager
def _state_guard(directory: Path):
    """Serialize short read-modify-write operations, including stale lock removal.

    The guard file stays in place so contenders always lock the same file.
    Closing the handle (including on process exit) releases the OS lock.
    """
    _local_path(directory).mkdir(exist_ok=True)
    with _local_path(directory / ".guard").open("a+b") as guard:
        if os.fstat(guard.fileno()).st_nlink != 1:
            raise ValueError("Invalid state guard")
        if os.name == "nt":
            import msvcrt

            guard.seek(0)
            msvcrt.locking(guard.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(guard, fcntl.LOCK_EX)
        yield


def _process_gone(pid: int) -> bool:
    """Treat inaccessible processes as live. Never use os.kill on Windows."""
    if pid == os.getpid():
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() == 87  # ERROR_INVALID_PARAMETER
        try:
            return kernel.WaitForSingleObject(wintypes.HANDLE(handle), 0) == 0
        finally:
            kernel.CloseHandle(wintypes.HANDLE(handle))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        pass
    return False


class WorkspaceLockedError(RuntimeError):
    """Another owner holds the workspace or its lock cannot be verified."""


class WorkspaceLock:
    def __init__(self, workspace: Path, owner_id: str, stale_seconds: float = 3600.0):
        root = Path(workspace).resolve(strict=True)
        if not root.is_dir():
            raise NotADirectoryError("Workspace must be a directory")
        validate_task_id(owner_id)
        if (type(stale_seconds) not in (float, int) or stale_seconds < 0
                or not math.isfinite(stale_seconds)):
            raise ValueError("Stale interval must be finite and nonnegative")
        self.path = root / ".nexus_state" / "workspace.lock"
        self.owner_id = owner_id
        self.stale_seconds = stale_seconds
        self._metadata = None

    def _read(self) -> dict:
        path = _local_path(self.path)
        if not path.is_file() or path.stat().st_nlink != 1:
            raise WorkspaceLockedError("Unsafe workspace lock")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError
            validate_task_id(data["owner_id"])
            pid = data["pid"]
            if type(pid) is not int or not 0 < pid <= 0x7FFFFFFF:
                raise ValueError
            return data
        except (ValueError, KeyError, TypeError):
            raise WorkspaceLockedError("Invalid workspace lock") from None

    def _stale(self) -> bool:
        data = self._read()
        try:
            acquired = data["acquired_at"]
            if isinstance(acquired, str):
                instant = datetime.fromisoformat(acquired)
                if instant.tzinfo is None:
                    return False
                acquired = instant.timestamp()
            if type(acquired) not in (int, float) or not math.isfinite(acquired):
                return False
            return time.time() - acquired >= self.stale_seconds and _process_gone(data["pid"])
        except (KeyError, ValueError, OverflowError, OSError):
            return False

    def acquire(self) -> None:
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        with _state_guard(self.path.parent):
            path = _local_path(self.path)
            try:
                fd = os.open(path, flags, 0o600)
            except FileExistsError:
                if not self._stale():
                    raise WorkspaceLockedError("Workspace is locked") from None
                path.unlink()
                fd = os.open(path, flags, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    metadata = {
                        "owner_id": self.owner_id, "pid": os.getpid(), "acquired_at": timestamp(),
                    }
                    json.dump(metadata, stream)
            except BaseException:
                path.unlink(missing_ok=True)
                raise
            self._metadata = metadata

    def release(self) -> None:
        if self._metadata is None or self._metadata["pid"] != os.getpid():
            return
        with _state_guard(self.path.parent):
            if _local_path(self.path).exists() and self._read() == self._metadata:
                self.path.unlink()
            self._metadata = None

    def __enter__(self) -> "WorkspaceLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.release()
