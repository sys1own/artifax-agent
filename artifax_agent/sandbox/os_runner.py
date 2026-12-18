"""Cross-platform OS sandbox for every external process artifax-agent launches (Layer 1).

* Environment: rebuilt from an allowlist, so API keys, tokens and proxies never reach the child.
* Linux: `setrlimit` (CPU seconds, address space, file size, open files) in the child before exec, own session.
* macOS: `setrlimit` (RLIMIT_AS is not enforced by the kernel) plus a 50 ms resident-set watchdog that `killpg`s.
* Windows: a Job Object with a process-memory limit and kill-on-close, via ctypes.
* All platforms: a wall-clock timeout that kills the whole process tree.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

from ..schemas.errors import SandboxError

__all__ = ["SandboxLimits", "RunResult", "run_sandboxed", "scrubbed_env", "ENV_ALLOWLIST"]

ENV_ALLOWLIST = frozenset({
    "PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "SystemRoot", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "TMPDIR",
    "LANG", "LC_ALL", "CARGO_HOME", "RUSTUP_HOME", "RUSTUP_TOOLCHAIN", "LOCALAPPDATA", "APPDATA", "PROGRAMDATA",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
})
_SECRET_MARKERS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL", "PROXY", "AUTH")
_WATCHDOG_PERIOD_S = 0.05


@dataclass(frozen=True)
class SandboxLimits:
    timeout_s: float = 60.0
    cpu_s: int | None = None
    max_rss_mb: int | None = 2048
    address_space_mb: int | None = None  # leave None for compilers (they reserve large virtual ranges)
    max_file_mb: int | None = 512
    max_open_files: int | None = 1024


@dataclass(frozen=True)
class RunResult:
    returncode: int
    stdout: bytes
    stderr: bytes
    wall_s: float
    killed_reason: str | None = None

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and self.killed_reason is None


def scrubbed_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if k in ENV_ALLOWLIST and not any(m in k.upper() for m in _SECRET_MARKERS)}
    env.setdefault("LANG", "C.UTF-8")
    for k, v in (extra or {}).items():
        if any(m in k.upper() for m in _SECRET_MARKERS):
            raise SandboxError("SANDBOX_SECRET_ENV", f"refusing to pass secret-looking variable {k}")
        env[k] = v
    return env


def _posix_preexec(limits: SandboxLimits):
    def apply() -> None:  # runs in the child between fork and exec
        import resource
        os.setsid()
        if limits.cpu_s:
            resource.setrlimit(resource.RLIMIT_CPU, (limits.cpu_s, limits.cpu_s + 1))
        if limits.address_space_mb and sys.platform.startswith("linux"):
            b = limits.address_space_mb * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_AS, (b, b))
        if limits.max_file_mb:
            b = limits.max_file_mb * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_FSIZE, (b, b))
        if limits.max_open_files:
            soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
            n = min(limits.max_open_files, hard if hard != resource.RLIM_INFINITY else limits.max_open_files)
            resource.setrlimit(resource.RLIMIT_NOFILE, (n, hard))
    return apply


def _tree_rss_kb(pgid: int) -> int:
    """Resident set of every process in the group (Linux /proc, macOS `ps`)."""
    total = 0
    if sys.platform.startswith("linux"):
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                if os.getpgid(int(entry)) != pgid:
                    continue
                with open(f"/proc/{entry}/status", encoding="ascii", errors="replace") as fh:
                    for line in fh:
                        if line.startswith("VmRSS:"):
                            total += int(line.split()[1])
                            break
            except (OSError, ValueError):
                continue
        return total
    try:
        out = subprocess.run(["ps", "-o", "rss=", "-g", str(pgid)], capture_output=True, timeout=2, check=False)
        return sum(int(x) for x in out.stdout.split() if x.isdigit())
    except (OSError, subprocess.SubprocessError):
        return 0


def _windows_job(proc: subprocess.Popen, limits: SandboxLimits):  # pragma: no cover - exercised on Windows CI only
    import ctypes
    from ctypes import wintypes

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [(n, ctypes.c_ulonglong) for n in ("r", "w", "o", "rb", "wb", "ob")]

    class BASIC(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]

    class EXTENDED(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", BASIC), ("IoInfo", IO_COUNTERS), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    job = k32.CreateJobObjectW(None, None)
    if not job:
        raise SandboxError("SANDBOX_JOB_OBJECT", "CreateJobObjectW failed")
    info = EXTENDED()
    flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if limits.max_rss_mb:
        flags |= 0x0200  # JOB_OBJECT_LIMIT_JOB_MEMORY
        info.JobMemoryLimit = limits.max_rss_mb * 1024 * 1024
    info.BasicLimitInformation.LimitFlags = flags
    if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
        raise SandboxError("SANDBOX_JOB_OBJECT", "SetInformationJobObject failed")
    handle = k32.OpenProcess(0x1F0FFF, False, proc.pid)
    if not handle or not k32.AssignProcessToJobObject(job, handle):
        raise SandboxError("SANDBOX_JOB_OBJECT", "AssignProcessToJobObject failed")
    k32.CloseHandle(handle)
    return job, k32


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        if sys.platform == "win32":  # pragma: no cover
            proc.kill()
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        pass


def run_sandboxed(argv: Sequence[str], *, stdin: bytes = b"", cwd: Path | None = None,
                  limits: SandboxLimits = SandboxLimits(), env_extra: Mapping[str, str] | None = None) -> RunResult:
    env = scrubbed_env(env_extra)
    started = time.monotonic()
    kwargs: dict = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        cwd=str(cwd) if cwd else None, env=env)
    if sys.platform == "win32":  # pragma: no cover
        kwargs["creationflags"] = 0x00000200 | 0x08000000  # NEW_PROCESS_GROUP | NO_WINDOW
    else:
        kwargs["preexec_fn"] = _posix_preexec(limits)
    try:
        proc = subprocess.Popen(list(argv), **kwargs)
    except OSError as exc:
        raise SandboxError("SANDBOX_SPAWN_FAILED", f"{Path(argv[0]).name}: {exc}") from exc
    job = _windows_job(proc, limits) if sys.platform == "win32" else None
    reason: list[str] = []
    stop = threading.Event()

    def watchdog() -> None:
        while not stop.wait(_WATCHDOG_PERIOD_S):
            if time.monotonic() - started > limits.timeout_s:
                reason.append("WALL_CLOCK_TIMEOUT")
                _kill_tree(proc)
                return
            if limits.max_rss_mb and sys.platform != "win32" and _tree_rss_kb(proc.pid) > limits.max_rss_mb * 1024:
                reason.append("RSS_LIMIT_EXCEEDED")
                _kill_tree(proc)
                return

    thread = threading.Thread(target=watchdog, daemon=True)
    thread.start()
    try:
        out, err = proc.communicate(stdin)
    finally:
        stop.set()
        thread.join(timeout=1.0)
        if job is not None:  # pragma: no cover
            job[1].CloseHandle(job[0])
    rc = proc.returncode
    if rc is not None and rc < 0 and not reason:
        sig = -rc
        if sig in (getattr(signal, "SIGXCPU", -1),):
            reason.append("CPU_LIMIT_EXCEEDED")
    return RunResult(returncode=rc if rc is not None else -1, stdout=out, stderr=err,
                     wall_s=time.monotonic() - started, killed_reason=reason[0] if reason else None)
