"""Background RunManager with per-project write lock, ProcessRunner / ThreadRunner, and cancellation (§4.1–§4.2)."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from ..schemas.errors import ArtifaxError, ConfigError
from ..service import ART, LOCK_NAME
from ..service.locking import CancelFlag, is_pid_alive, read_lock_pid
from .config import WebConfig
from .project_store import ProjectStore
from .worker import run_job

__all__ = ["RunHandle", "RunManager"]

_ENV_PREFIXES = ("ARTIFAX_", "HYPO_", "CARGO_", "RUSTUP_", "LC_", "LANG", "PYTHON")
_ENV_EXACT = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "TMPDIR",
        "TEMP",
        "TMP",
        "SYSTEMROOT",
        "COMSPEC",
        "GEMINI_API_KEY",
        "OPENAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "OPENROUTER_API_KEY",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        # network egress (P0-4): a worker behind a corporate/sandbox proxy cannot reach any provider without these.
        # They are passed to the child process only and never logged or written to job.json.
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
        "all_proxy",
    }
)


def _sanitized_worker_env() -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in os.environ.items():
        if k in _ENV_EXACT or k.startswith(_ENV_PREFIXES):
            out[k] = v
    return out


@dataclass
class RunHandle:
    project_id: str
    workspace: Path
    runner: str
    started_monotonic: float = field(default_factory=time.monotonic)
    proc: subprocess.Popen[Any] | None = None
    thread: threading.Thread | None = None
    pid: int | None = None
    cancel_requested: str | None = None
    exit_code: int | None = None
    log_fh: Any = None

    def is_alive(self) -> bool:
        if self.proc is not None:
            rc = self.proc.poll()
            if rc is not None:
                self.exit_code = rc
                self._close_log()
                return False
            return True
        if self.thread is not None:
            return self.thread.is_alive()
        if self.pid is not None:
            return is_pid_alive(self.pid) is True
        return False

    def _close_log(self) -> None:
        if self.log_fh is not None:
            try:
                self.log_fh.close()
            except Exception:
                pass
            self.log_fh = None


class RunManager:
    """Coordinates exclusive per-project runs, concurrency caps, cooperative cancel, and restart reattach."""

    def __init__(
        self,
        config: WebConfig,
        store: ProjectStore,
        *,
        assembler: Callable[..., tuple[Any, Any, Any]] | None = None,
        tech_spec_client_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.assembler = assembler
        self.tech_spec_client_factory = tech_spec_client_factory
        self._lock = threading.RLock()
        self._handles: dict[str, RunHandle] = {}
        self.reattach()

    def _prune_finished(self) -> None:
        dead = [pid for pid, h in self._handles.items() if not h.is_alive()]
        for pid in dead:
            h = self._handles.pop(pid, None)
            if h is not None:
                h._close_log()

    def active_ids(self) -> list[str]:
        with self._lock:
            self._prune_finished()
            return sorted(self._handles.keys())

    def is_running(self, project_id: str) -> bool:
        with self._lock:
            self._prune_finished()
            h = self._handles.get(project_id)
            if h is not None and h.is_alive():
                return True
        try:
            ws = self.store.resolve_dir(project_id, must_exist=True)
            lp = ws / ART / LOCK_NAME
            if lp.is_file():
                pid = read_lock_pid(lp)
                if pid is not None and is_pid_alive(pid) is not False:
                    return True
        except Exception:
            pass
        return False

    def reattach(self) -> None:
        """Adopt detached worker processes still running after a server restart (§4.1)."""
        if not self.store.root.is_dir():
            return
        with self._lock:
            for entry in sorted(self.store.root.iterdir()):
                if not entry.is_dir() or entry.name == ".artifax-web" or entry.is_symlink():
                    continue
                wpid_path = entry / ART / "web" / "worker.pid"
                lock_path = entry / ART / LOCK_NAME
                if not wpid_path.is_file():
                    continue
                pid = read_lock_pid(wpid_path)
                lock_pid = read_lock_pid(lock_path) if lock_path.is_file() else None
                if pid is not None and is_pid_alive(pid) is True and (lock_pid is None or lock_pid == pid):
                    self._handles[entry.name] = RunHandle(
                        project_id=entry.name,
                        workspace=entry.resolve(),
                        runner="process",
                        pid=pid,
                    )
                else:
                    wpid_path.unlink(missing_ok=True)

    def start_job(self, project_id: str, job: Mapping[str, Any]) -> RunHandle:
        ws = self.store.resolve_dir(project_id, must_exist=True)
        with self._lock:
            self._prune_finished()
            if project_id in self._handles:
                raise ArtifaxError("PROJECT_BUSY", "a run is already active for this project")
            lp = ws / ART / LOCK_NAME
            if lp.is_file():
                pid = read_lock_pid(lp)
                if pid is not None and is_pid_alive(pid) is not False:
                    err = ArtifaxError("PROJECT_BUSY", "an external artifax process holds this workspace")
                    err.busy_kind = "external_process"  # type: ignore[attr-defined]
                    raise err
            if len(self._handles) >= self.config.max_concurrent_runs:
                err = ArtifaxError(
                    "RUN_CAPACITY",
                    f"concurrency limit ({self.config.max_concurrent_runs}) reached",
                )
                err.running = sorted(self._handles.keys())  # type: ignore[attr-defined]
                raise err

            web_dir = ws / ART / "web"
            web_dir.mkdir(parents=True, exist_ok=True)
            job_path = web_dir / "job.json"
            safe_job = dict(job)
            # Never store API keys in job.json
            safe_job.pop("api_key", None)
            tmp = job_path.with_name("job.json.tmp")
            tmp.write_text(json.dumps(safe_job, indent=1, sort_keys=True, default=str), encoding="utf-8")
            if os.name != "nt":
                try:
                    os.chmod(tmp, 0o600)
                except OSError:
                    pass
            os.replace(tmp, job_path)

            if self.config.runner == "thread":
                handle = self._spawn_thread(project_id, ws, safe_job)
            else:
                handle = self._spawn_process(project_id, ws, job_path)
            self._handles[project_id] = handle
            return handle

    def _spawn_thread(self, project_id: str, ws: Path, job: Mapping[str, Any]) -> RunHandle:
        handle = RunHandle(project_id=project_id, workspace=ws, runner="thread")

        def _target() -> None:
            try:
                rc = run_job(ws, job, pricing=self.config.pricing, assembler=self.assembler,
                             tech_spec_client_factory=self.tech_spec_client_factory)
                handle.exit_code = rc
            finally:
                with self._lock:
                    if self._handles.get(project_id) is handle:
                        self._handles.pop(project_id, None)

        t = threading.Thread(target=_target, name=f"artifax-run-{project_id}", daemon=True)
        handle.thread = t
        t.start()
        return handle

    def _spawn_process(self, project_id: str, ws: Path, job_path: Path) -> RunHandle:
        log_path = ws / ART / "web" / "worker.log"
        log_fh = open(log_path, "ab")  # noqa: SIM115
        cmd = [sys.executable, "-m", "artifax_agent.web.worker", "--workspace", str(ws), "--job", str(job_path)]
        popen_kw: dict[str, Any] = {
            "cwd": str(ws),
            "env": _sanitized_worker_env(),
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": log_fh,
        }
        if sys.platform == "win32":  # pragma: no cover
            popen_kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_kw["start_new_session"] = True
        proc = subprocess.Popen(cmd, **popen_kw)
        (ws / ART / "web" / "worker.pid").write_text(str(proc.pid), encoding="utf-8")
        return RunHandle(
            project_id=project_id,
            workspace=ws,
            runner="process",
            proc=proc,
            pid=proc.pid,
            log_fh=log_fh,
        )

    def cancel(self, project_id: str, mode: str) -> None:
        ws = self.store.resolve_dir(project_id, must_exist=True)
        with self._lock:
            self._prune_finished()
            handle = self._handles.get(project_id)
        if handle is None or not handle.is_alive():
            raise ConfigError("NOT_RUNNING", f"project {project_id!r} has no active run")
        handle.cancel_requested = mode
        if mode in ("pause", "stop"):
            CancelFlag(ws).set(mode)  # type: ignore[arg-type]
            return
        if mode == "kill":
            if handle.runner == "thread":
                CancelFlag(ws).set("stop")
                return
            pid = handle.pid or (handle.proc.pid if handle.proc is not None else None)
            if pid is not None:
                self._kill_process_group(pid)

    def _kill_process_group(self, pid: int) -> None:
        if sys.platform == "win32":  # pragma: no cover
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
            return
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except OSError:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                return

        def _force() -> None:
            time.sleep(5.0)
            if is_pid_alive(pid) is True:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except OSError:
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except OSError:
                        pass

        threading.Thread(target=_force, daemon=True).start()

    def wait_for(self, project_id: str, timeout_s: float = 30.0) -> bool:
        """Test helper: wait for an active run handle to finish."""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            with self._lock:
                self._prune_finished()
                if project_id not in self._handles:
                    return True
            time.sleep(0.05)
        return False

    def shutdown(self) -> None:
        with self._lock:
            self._prune_finished()
            handles = list(self._handles.values())
        for h in handles:
            try:
                CancelFlag(h.workspace).set("pause")
            except Exception:
                pass
        deadline = time.monotonic() + min(self.config.shutdown_grace_s, 5.0 if self.config.runner == "thread" else 20.0)
        while time.monotonic() < deadline:
            if not any(h.is_alive() for h in handles):
                break
            time.sleep(0.1)
        if self.config.stop_workers_on_exit:
            for h in handles:
                if h.is_alive() and h.pid is not None and h.runner == "process":
                    self._kill_process_group(h.pid)
        if self.config.runner == "thread":
            try:
                from hypo_verify.runtime.isolation import shutdown_z3_executor

                shutdown_z3_executor()
            except Exception:
                pass
