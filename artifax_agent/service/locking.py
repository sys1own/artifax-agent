"""Exclusive workspace RunLock (with stale-PID reclaim, G5) and file-backed CancelFlag."""
from __future__ import annotations

import errno
import os
import sys
import time
from pathlib import Path
from typing import Any, Literal

from ..schemas.errors import ConfigError
from . import ART, LOCK_NAME

__all__ = ["RunLock", "CancelFlag", "CancelMode", "is_pid_alive", "read_lock_pid", "STALE_LOCK_AGE_S"]

CancelMode = Literal["pause", "stop"]
STALE_LOCK_AGE_S = 30.0


def is_pid_alive(pid: int) -> bool | None:
    """Return True if pid is alive, False if definitely dead, or None if indeterminate."""
    if pid <= 0:
        return False
    if sys.platform == "win32":  # pragma: no cover
        try:
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                err = ctypes.GetLastError()
                if err == 87:  # ERROR_INVALID_PARAMETER -> no such process
                    return False
                if err == 5:  # ERROR_ACCESS_DENIED -> process exists
                    return True
                return None
            try:
                code = ctypes.c_ulong()
                if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return code.value == STILL_ACTIVE
                return None
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            return None
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return False
        if exc.errno == errno.EPERM:
            return True
        return None


def read_lock_pid(lock_path: Path) -> int | None:
    """Parse the integer PID from a run.lock file, or None if unreadable/invalid."""
    try:
        raw = lock_path.read_text(encoding="utf-8").strip()
        return int(raw.splitlines()[0].strip()) if raw else None
    except (OSError, ValueError):
        return None


class RunLock:
    """Exclusive writer lock for run/resume with stale-PID reclaim (G5)."""

    def __init__(self, art: Path, *, stale_age_s: float = STALE_LOCK_AGE_S) -> None:
        self.path = Path(art) / LOCK_NAME
        self.stale_age_s = float(stale_age_s)
        self.fd: int | None = None

    def _try_reclaim_stale(self) -> bool:
        if not self.path.is_file():
            return False
        try:
            st = self.path.stat()
        except OSError:
            return False
        age = time.time() - st.st_mtime
        if age < self.stale_age_s:
            return False
        pid = read_lock_pid(self.path)
        if pid is None:
            return False
        alive = is_pid_alive(pid)
        if alive is False:
            try:
                self.path.unlink(missing_ok=True)
                print(f"[artifax] reclaimed stale {ART}/{LOCK_NAME} (dead pid {pid}, age {age:.0f}s)", file=sys.stderr)
                return True
            except OSError:
                return False
        return False

    def acquire(self) -> "RunLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for attempt in range(2):
            try:
                self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(self.fd, str(os.getpid()).encode("ascii"))
                return self
            except FileExistsError as exc:
                if attempt == 0 and self._try_reclaim_stale():
                    continue
                raise ConfigError(
                    "WORKSPACE_LOCKED",
                    f"another artifax run/resume holds this workspace (remove {ART}/{LOCK_NAME} if no run is alive)",
                ) from exc
        raise ConfigError("WORKSPACE_LOCKED", f"unable to acquire {ART}/{LOCK_NAME}")  # pragma: no cover

    def release(self) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            finally:
                self.fd = None
        self.path.unlink(missing_ok=True)

    def __enter__(self) -> "RunLock":
        return self.acquire()

    def __exit__(self, *exc: Any) -> None:
        self.release()


class CancelFlag:
    """File-backed cooperative cancellation flag at `.artifax/web/CANCEL`."""

    def __init__(self, workspace: Path) -> None:
        self.path = Path(workspace) / ART / "web" / "CANCEL"

    def set(self, mode: CancelMode) -> None:
        if mode not in ("pause", "stop"):
            raise ValueError(f"unsupported cancel mode: {mode!r}")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(mode + "\n", encoding="utf-8", newline="\n")
        os.replace(tmp, self.path)

    def read(self) -> CancelMode | None:
        if not self.path.is_file():
            return None
        try:
            raw = self.path.read_text(encoding="utf-8").strip().lower()
        except OSError:
            return None
        if raw in ("pause", "stop"):
            return raw  # type: ignore[return-value]
        return None

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)

    def __call__(self) -> CancelMode | None:
        return self.read()
