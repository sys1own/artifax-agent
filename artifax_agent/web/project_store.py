"""On-disk project registry, slug/containment security, metadata, chat log, and status derivation (Layer 5)."""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import threading
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from hypo_verify.llm.errors import redact_secrets

from ..control.fsm import TERMINAL_STATES
from ..docs_writer.dossier import read_assumed_values
from ..schemas.engine_contract import with_user_symbols
from ..schemas.errors import DESIGN_CERTIFIED_VERDICTS, INFEASIBILITY_VERDICTS, ArtifaxError, ConfigError
from ..service import ART, DB_NAME, LOCK_NAME
from ..service.lineage import verify_lineage
from ..service.locking import is_pid_alive, read_lock_pid
from ..service.readonly import latest_run, open_db, integrity_failures, stated_goal
from ..storage.state_db import utc_now
from .assumptions import assumed_law_texts, assumptions_in_core
from .schemas import (
    BudgetView,
    ChatEntryOut,
    ExportAvailability,
    Intent,
    LineageView,
    PhaseKey,
    ProjectDetailOut,
    ProjectOut,
    RunView,
    ScopeBadge,
    SimExportStatus,
    SkippedDirOut,
    Status,
    TrashItemOut,
)

__all__ = [
    "ProjectStore",
    "PROJECT_ID_PATTERN",
    "RESERVED_IDS",
    "phase_for_state",
    "STATUS_LABELS",
    "ALLOWED_INTENTS",
]

PROJECT_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
RESERVED_IDS = frozenset(
    {
        ".artifax-web",
        "api",
        "static",
        "trash",
        "new",
        "con",
        "nul",
        "aux",
        "prn",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)

MAX_META_BYTES = 16 * 1024
MAX_CHAT_BYTES = 5 * 1024 * 1024

AUDIT_FAILED_LABEL = "Audit failed: stored results do not match the seals"
STATUS_LABELS: dict[Status, str] = {
    "DRAFT": "Not started",
    "RUNNING": "Running",
    "INIT_INTERRUPTED": "Setup interrupted",
    "PAUSED": "Paused",
    "FAILED": "Run failed",
    "BUDGET_CAPPED": "Budget reached",
    "STALLED": "Stalled",
    "CERTIFIED_GOAL": "Goal certified",
    "CERTIFIED_PARETO": "Pareto certified",
    "CERTIFIED_INFEASIBLE": "Infeasible (certified)",
    "HALTED_INTEGRITY": "Integrity halt",
    "HALTED_TOOLCHAIN": "Toolchain halt",
    "UNREADABLE": "Cannot open",
}

ALLOWED_INTENTS: dict[Status, list[Intent]] = {
    "DRAFT": ["start"],
    "RUNNING": ["ask"],
    "INIT_INTERRUPTED": ["start"],
    "PAUSED": ["resume", "iterate", "ask"],
    "FAILED": ["resume", "iterate", "ask"],
    "BUDGET_CAPPED": ["resume", "iterate", "ask"],
    "STALLED": ["iterate", "ask"],
    "CERTIFIED_GOAL": ["iterate", "ask"],
    "CERTIFIED_PARETO": ["iterate", "ask"],
    "CERTIFIED_INFEASIBLE": ["iterate", "ask"],
    "HALTED_INTEGRITY": ["ask"],
    "HALTED_TOOLCHAIN": ["iterate", "ask"],
    "UNREADABLE": [],
}

_STATE_TO_PHASE: dict[str, PhaseKey] = {
    "INIT_LOCK": "understand",
    "INIT": "diagnose",
    "DIAGNOSE_SIM_BOTTLENECK": "diagnose",
    "PROPOSE_HYPOTHESIS": "propose",
    "DEDUP_AND_REFUTATION_FILTER": "propose",
    "RUN_FALSUM": "verify",
    "UPDATE_REFUTATION_LEDGER": "integrate",
    "PROPOSE_WIRING": "integrate",
    "INTEGRATION_CONSISTENCY_GATE": "integrate",
    "RECONCILE_CONTRADICTION": "integrate",
    "COMPILE_AND_OPTIMIZE_SIM": "simulate",
    "EVALUATE_TERMINATION": "evaluate",
    "FINALIZE_DOSSIER": "finalize",
}


def phase_for_state(state: str | None) -> PhaseKey:
    if not state:
        return "understand"
    if state in TERMINAL_STATES:
        return "finalize"
    return _STATE_TO_PHASE.get(state, "diagnose")


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(data, indent=1, sort_keys=True, default=str).encode("utf-8")
    if len(raw) > MAX_META_BYTES:
        raise ConfigError("META_TOO_LARGE", "project_meta.json exceeds 16 KiB limit")
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(raw)
    if os.name != "nt":
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
    os.replace(tmp, path)


def _slugify(text: str, *, max_len: int = 48) -> str:
    norm = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", norm).strip("-")
    slug = slug[:max_len].strip("-")
    return slug or "project"


def _strip_hex_suffix(project_id: str) -> str:
    return re.sub(r"-[0-9a-f]{4}$", "", project_id)


def _scope_badge(profile: str | None, epistemic_scope: str | None) -> tuple[ScopeBadge, bool]:
    cond = epistemic_scope == "CONDITIONAL_SHBT_MODEL"
    p = (profile or "standard").lower()
    if p in ("shbt", "shbt_extended") or cond:
        return "SHBT", cond
    if p in ("auto-frontier", "auto_frontier"):
        return "AUTO", cond
    return "STD", cond


class ProjectStore:
    """Manages the `<projects_dir>` registry with strict path containment and CLI interop."""

    def __init__(self, projects_dir: Path) -> None:
        self.root = Path(projects_dir).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            try:
                os.chmod(self.root, 0o700)
            except OSError:
                pass
        self.web_private = self.root / ".artifax-web"
        self.trash_dir = self.web_private / "trash"
        self.tmp_dir = self.web_private / "tmp"
        for d in (self.web_private, self.trash_dir, self.tmp_dir):
            d.mkdir(parents=True, exist_ok=True)
            if os.name != "nt":
                try:
                    os.chmod(d, 0o700)
                except OSError:
                    pass
        server_json = self.web_private / "server.json"
        if not server_json.is_file():
            _atomic_write_json(server_json, {"schema": "artifax.web.server.v1", "created_utc": utc_now()})
        self._cache_lock = threading.RLock()
        self._summary_cache: dict[str, tuple[tuple[int, int, int, int], ProjectOut]] = {}
        self._export_leases: dict[str, int] = {}

    # -------------------------------------------------------------------------------------- security / containment
    def validate_id(self, project_id: str) -> str:
        if (
            not project_id
            or not PROJECT_ID_PATTERN.match(project_id)
            or project_id in RESERVED_IDS
            or project_id.endswith(("-wal", "-shm"))
        ):
            raise ConfigError("INVALID_PROJECT_ID", "invalid project identifier")
        return project_id

    def resolve_dir(self, project_id: str, *, must_exist: bool = True) -> Path:
        """Single containment gate used by every route (S1)."""
        pid = self.validate_id(project_id)
        candidate = self.root / pid
        if candidate.is_symlink():
            raise ConfigError("PATH_ESCAPE", "symlinked project directories are not allowed")
        if must_exist:
            if not candidate.is_dir():
                raise ConfigError("PROJECT_NOT_FOUND", f"project {pid!r} not found")
            resolved = candidate.resolve(strict=True)
        else:
            resolved = candidate.resolve(strict=False)
        if not resolved.is_relative_to(self.root):
            raise ConfigError("PATH_ESCAPE", "project path escapes projects root")
        art = resolved / ART
        if art.is_symlink():
            raise ConfigError("PATH_ESCAPE", "symlinked .artifax directory is not allowed")
        return resolved

    def new_id(self, hint: str | None = None, *, parent_id: str | None = None) -> str:
        if parent_id:
            children = self.children_of(parent_id)
            base = _slugify(_strip_hex_suffix(parent_id), max_len=38)
            prefix = f"{base}-r{len(children) + 1}"
        else:
            prefix = _slugify(hint or "project", max_len=48)
        for _ in range(8):
            cid = f"{prefix}-{secrets.token_hex(2)}"
            if PROJECT_ID_PATTERN.match(cid) and cid not in RESERVED_IDS and not (self.root / cid).exists():
                return cid
        raise ConfigError("PROJECT_ID_CONFLICT", "unable to allocate a unique project id")

    # --------------------------------------------------------------------------------------------- export leases
    def acquire_export_lease(self, project_id: str) -> None:
        with self._cache_lock:
            self._export_leases[project_id] = self._export_leases.get(project_id, 0) + 1

    def release_export_lease(self, project_id: str) -> None:
        with self._cache_lock:
            n = self._export_leases.get(project_id, 0)
            if n <= 1:
                self._export_leases.pop(project_id, None)
            else:
                self._export_leases[project_id] = n - 1

    def is_exporting(self, project_id: str) -> bool:
        with self._cache_lock:
            return self._export_leases.get(project_id, 0) > 0

    # -------------------------------------------------------------------------------------------------- metadata
    def meta_path(self, ws: Path) -> Path:
        return ws / ART / "web" / "project_meta.json"

    def read_meta(self, ws: Path, *, project_id: str, write_if_missing: bool = True) -> dict[str, Any]:
        mp = self.meta_path(ws)
        if mp.is_file() and not mp.is_symlink():
            try:
                data = json.loads(mp.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except (OSError, ValueError):
                pass
        # CLI adoption: synthesize meta from sealed state if DB exists
        meta = self._synthesize_meta(ws, project_id)
        if write_if_missing:
            try:
                _atomic_write_json(mp, meta)
            except Exception:
                pass
        return meta

    def _synthesize_meta(self, ws: Path, project_id: str) -> dict[str, Any]:
        display_name = project_id
        created_utc = utc_now()
        profile = "standard"
        origin = "cli_adopted" if (ws / ART / DB_NAME).is_file() else "web"
        if (ws / ART / DB_NAME).is_file():
            try:
                db = open_db(ws, read_only=True)
                try:
                    row = latest_run(db)
                    created_utc = str(row["started_at_utc"] or created_utc)
                    ts = json.loads(row["task_spec_json"] or "{}")
                    if ts.get("task_id"):
                        display_name = str(ts["task_id"])[:80]
                    prof = str(ts.get("physics_profile") or "STANDARD")
                    profile = {"STANDARD": "standard", "SHBT_EXTENDED": "shbt", "AUTO_FRONTIER": "auto-frontier"}.get(
                        prof, "standard"
                    )
                finally:
                    db.close()
            except Exception:
                pass
        return {
            "schema": "artifax.web.project_meta.v1",
            "project_id": project_id,
            "display_name": display_name[:80],
            "created_utc": created_utc,
            "origin": origin,
            "directive_mode": "goal",
            "physics_profile": profile,
            "pinned": False,
            "archived": False,
            "tags": [],
            "parent": None,
            "last_intent": "start",
            "notes": "",
        }

    def write_meta(self, ws: Path, meta: dict[str, Any]) -> None:
        _atomic_write_json(self.meta_path(ws), meta)
        with self._cache_lock:
            self._summary_cache.pop(ws.name, None)

    def create_project(
        self,
        *,
        display_name: str | None = None,
        physics_profile: str = "standard",
        origin: str = "web",
        parent: dict[str, Any] | None = None,
        directive_mode: str = "goal",
        parent_id_for_slug: str | None = None,
    ) -> ProjectOut:
        pid = self.new_id(display_name, parent_id=parent_id_for_slug)
        ws = self.root / pid
        try:
            os.mkdir(ws)
        except FileExistsError:
            pid = self.new_id(display_name, parent_id=parent_id_for_slug)
            ws = self.root / pid
            os.mkdir(ws)
        now = utc_now()
        meta = {
            "schema": "artifax.web.project_meta.v1",
            "project_id": pid,
            "display_name": (display_name.strip()[:80] if display_name and display_name.strip() else pid),
            "created_utc": now,
            "origin": origin,
            "directive_mode": directive_mode,
            "physics_profile": physics_profile,
            "pinned": False,
            "archived": False,
            "tags": [],
            "parent": parent,
            "last_intent": "iterate" if parent else "start",
            "notes": "",
        }
        self.write_meta(ws, meta)
        return self.summarize_project(pid, is_running_cb=lambda _: False)

    # ----------------------------------------------------------------------------------------- status derivation
    def _lock_pid_alive(self, ws: Path) -> bool:
        lock_path = ws / ART / LOCK_NAME
        if not lock_path.is_file():
            return False
        pid = read_lock_pid(lock_path)
        if pid is None:
            return False
        alive = is_pid_alive(pid)
        return alive is not False

    def derive_status(
        self,
        ws: Path,
        *,
        is_running: bool = False,
    ) -> tuple[Status, str, dict[str, Any]]:
        """Derive (status, ui_label, state_info) from read-only StateDB + lock liveness (§3.3)."""
        db_path = ws / ART / DB_NAME
        if not (ws / ART).is_dir() or not db_path.is_file():
            if is_running:
                return "RUNNING", "Running · starting", {}
            return "DRAFT", STATUS_LABELS["DRAFT"], {}
        try:
            db = open_db(ws, read_only=True)
            try:
                row = db.query_one("SELECT * FROM runs ORDER BY started_at_utc DESC, rowid DESC LIMIT 1")
                if row is None:
                    return ("RUNNING", "Running · starting", {}) if is_running else ("DRAFT", STATUS_LABELS["DRAFT"], {})
                spend_row = db.query_one(
                    "SELECT COALESCE(SUM(CASE WHEN status='CRASH_CHARGED' THEN reserved_cost_usd "
                    "WHEN status='PENDING' THEN 0.0 ELSE actual_cost_usd END),0) AS usd, "
                    "COALESCE(SUM(CASE WHEN status IN ('PENDING','CRASH_CHARGED') THEN reserved_in ELSE actual_in END),0) AS tin, "
                    "COALESCE(SUM(CASE WHEN status IN ('PENDING','CRASH_CHARGED') THEN reserved_out ELSE actual_out END),0) AS tout, "
                    "COALESCE(SUM(CASE WHEN status='PENDING' THEN 1 ELSE 0 END),0) AS pend "
                    "FROM budget_reservations WHERE run_id=? AND status != 'CANCELLED'",
                    (row["run_id"],),
                )
                audit_failed = [] if is_running else integrity_failures(ws, db, row)
            finally:
                db.close()
        except Exception:
            return "UNREADABLE", STATUS_LABELS["UNREADABLE"], {}

        fsm_state = str(row["fsm_state"] or "")
        verdict = row["terminal_verdict"]
        cycle = int(row["current_cycle"] or 0)
        limits = json.loads(row["budget_limits_json"] or "{}")
        ctx = json.loads(row["fsm_context_json"] or "{}")
        task_spec = {}
        try:
            task_spec = json.loads(row["task_spec_json"] or "{}")
        except ValueError:
            task_spec = {}

        info: dict[str, Any] = {
            "run_id": row["run_id"],
            "fsm_state": fsm_state,
            "verdict": verdict,
            "cycle": cycle,
            "spent_usd": round(float(spend_row["usd"]), 6) if spend_row else 0.0,
            "input_tokens": int(spend_row["tin"]) if spend_row else 0,
            "output_tokens": int(spend_row["tout"]) if spend_row else 0,
            "pending_reservations": int(spend_row["pend"]) if spend_row else 0,
            "cap_usd": float(limits.get("max_cost_usd") or 0.0),
            "cycles_cap": int(limits.get("max_cycles") or 0),
            "substantive_cycles_used": max(0, cycle - min(max(0, int(ctx.get("untranslatable_cycles") or 0)), cycle)),
            "retry_cycles_used": min(max(0, int(ctx.get("untranslatable_cycles") or 0)), cycle),
            "wall_clock_s": float(row["wall_clock_used_s"] or 0.0),
            "wall_clock_cap_s": float(limits.get("max_wall_clock_s") or 0.0),
            "started_utc": str(row["started_at_utc"] or ""),
            "updated_utc": str(row["updated_at_utc"] or ""),
            "task_id": task_spec.get("task_id"),
            "regime": task_spec.get("physical_regime"),
            "physics_profile": task_spec.get("physics_profile"),
            "epistemic_scope": ctx.get("epistemic_scope") or task_spec.get("epistemic_scope"),
            "active_model_digest": row["active_model_digest"],
            "terminal_reason": str(ctx.get("terminal_reason") or ""),
        }

        if is_running or self._lock_pid_alive(ws):
            return "RUNNING", f"Running · cycle {cycle}", info
        if audit_failed:     # edited rows or an edited verdict are never presented as certified
            info["audit_failed"] = audit_failed
            info["verdict"] = None
            return "HALTED_INTEGRITY", AUDIT_FAILED_LABEL, info
        if row["task_lock_digest"] == "0" * 64 and (row["task_spec_json"] or "") == "{}":
            return "INIT_INTERRUPTED", STATUS_LABELS["INIT_INTERRUPTED"], info
        if fsm_state not in TERMINAL_STATES:
            crash = ws / ART / "web" / "crashed.json"
            if crash.is_file():  # P2-5: a worker that died with an error is a failure, never a calm pause
                try:
                    info["crash"] = json.loads(crash.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    info["crash"] = {}
                return "FAILED", f"Run failed at cycle {cycle}", info
            return "PAUSED", f"Paused at cycle {cycle}", info
        verdict_map: dict[str, Status] = {
            "BUDGET_EXHAUSTED_CHECKPOINTED": "BUDGET_CAPPED",
            "STALLED_CIRCUIT_BREAKER": "STALLED",
            "GOAL_ACHIEVED_CERTIFIED": "CERTIFIED_GOAL",
            "PARETO_CONVERGED_CERTIFIED": "CERTIFIED_PARETO",
            "FRONTIER_EXHAUSTED_CERTIFIED": "CERTIFIED_PARETO",
            "DEFINITIVE_INFEASIBILITY_CERTIFIED": "CERTIFIED_INFEASIBLE",
            "CONDITIONAL_INFEASIBILITY_CERTIFIED": "CERTIFIED_INFEASIBLE",
            "FATAL_INTEGRITY_HALT": "HALTED_INTEGRITY",
            "FATAL_TOOLCHAIN_HALT": "HALTED_TOOLCHAIN",
        }
        st = verdict_map.get(verdict or fsm_state, "PAUSED")
        label = STATUS_LABELS[st]
        if st == "BUDGET_CAPPED" and "USER_STOP" in info["terminal_reason"]:
            label = "Stopped by you"
        return st, label, info

    def _cache_key(self, ws: Path, is_running: bool) -> tuple[int, ...]:
        db_p = ws / ART / DB_NAME
        wal_p = ws / ART / (DB_NAME + "-wal")
        meta_p = self.meta_path(ws)
        db_m = db_p.stat().st_mtime_ns if db_p.is_file() else 0
        wal_s = wal_p.stat().st_size if wal_p.is_file() else 0
        meta_m = meta_p.stat().st_mtime_ns if meta_p.is_file() else 0
        man_p = ws / ART / "run_manifest.json"
        man_m = man_p.stat().st_mtime_ns if man_p.is_file() else 0
        return (db_m, wal_s, meta_m, man_m, 1 if is_running else 0)

    def summarize_project(
        self,
        project_id: str,
        *,
        is_running_cb: Callable[[str], bool],
        child_counts: dict[str, int] | None = None,
    ) -> ProjectOut:
        ws = self.resolve_dir(project_id, must_exist=True)
        running = is_running_cb(project_id)
        ck = self._cache_key(ws, running)
        if not running and child_counts is None:
            with self._cache_lock:
                cached = self._summary_cache.get(project_id)
                if cached is not None and cached[0] == ck:
                    return cached[1]
        meta = self.read_meta(ws, project_id=project_id)
        status, label, info = self.derive_status(ws, is_running=running)
        scope, cond_shbt = _scope_badge(
            info.get("physics_profile") or meta.get("physics_profile"),
            info.get("epistemic_scope"),
        )
        parent = meta.get("parent") or {}
        parent_id = parent.get("project_id") if isinstance(parent, dict) else None
        cc = child_counts.get(project_id, 0) if child_counts is not None else len(self.children_of(project_id))
        out = ProjectOut(
            project_id=project_id,
            display_name=str(meta.get("display_name") or project_id)[:80],
            status=status,
            status_label=label,
            verdict=info.get("verdict"),
            scope=scope,
            conditional_shbt=cond_shbt,
            cycle=int(info.get("cycle") or 0),
            spent_usd=float(info.get("spent_usd") or 0.0),
            cap_usd=float(info.get("cap_usd") or 0.0),
            created_utc=str(meta.get("created_utc") or info.get("started_utc") or utc_now()),
            updated_utc=str(info.get("updated_utc") or meta.get("created_utc") or utc_now()),
            parent_id=parent_id,
            child_count=cc,
            pinned=bool(meta.get("pinned", False)),
            archived=bool(meta.get("archived", False)),
            origin=str(meta.get("origin") or "web"),
            audit_failed=bool(info.get("audit_failed")),
        )
        if not running:
            with self._cache_lock:
                self._summary_cache[project_id] = (ck, out)
        return out

    def children_of(self, parent_id: str) -> list[str]:
        found: list[str] = []
        if not self.root.is_dir():
            return found
        for entry in sorted(self.root.iterdir()):
            if not entry.is_dir() or entry.is_symlink() or entry.name.startswith("."):
                continue
            if not PROJECT_ID_PATTERN.match(entry.name) or entry.name in RESERVED_IDS:
                continue
            mp = self.meta_path(entry)
            if not mp.is_file():
                continue
            try:
                meta = json.loads(mp.read_text(encoding="utf-8"))
                parent = meta.get("parent")
                if isinstance(parent, dict) and parent.get("project_id") == parent_id and not parent.get("detached"):
                    found.append(entry.name)
            except (OSError, ValueError):
                pass
        return found

    def list_projects(
        self,
        *,
        is_running_cb: Callable[[str], bool] = lambda _: False,
        q: str | None = None,
        status_filter: str | None = None,
        include_archived: bool = False,
        limit: int = 100,
        cursor: str | None = None,
    ) -> tuple[list[ProjectOut], str | None, list[SkippedDirOut]]:
        limit = max(1, min(int(limit), 200))
        skipped: list[SkippedDirOut] = []
        valid_ids: list[str] = []
        parent_map: dict[str, int] = {}

        for entry in sorted(self.root.iterdir()):
            if entry.name == ".artifax-web":
                continue
            if not entry.is_dir():
                continue
            if entry.is_symlink():
                skipped.append(SkippedDirOut(name_hint=entry.name[:64], reason="SYMLINK_NOT_ALLOWED"))
                continue
            if (
                not PROJECT_ID_PATTERN.match(entry.name)
                or entry.name in RESERVED_IDS
                or entry.name.endswith(("-wal", "-shm"))
            ):
                safe_hint = re.sub(r"[^A-Za-z0-9_.-]+", "_", entry.name)[:64]
                skipped.append(SkippedDirOut(name_hint=safe_hint, reason="INVALID_PROJECT_ID"))
                continue
            valid_ids.append(entry.name)
            mp = self.meta_path(entry)
            if mp.is_file():
                try:
                    m = json.loads(mp.read_text(encoding="utf-8"))
                    p = m.get("parent")
                    if isinstance(p, dict) and p.get("project_id") and not p.get("detached"):
                        pid = str(p["project_id"])
                        parent_map[pid] = parent_map.get(pid, 0) + 1
                except (OSError, ValueError):
                    pass

        items: list[ProjectOut] = []
        ql = (q or "").strip().lower()
        for pid in valid_ids:
            try:
                p = self.summarize_project(pid, is_running_cb=is_running_cb, child_counts=parent_map)
            except ConfigError:
                continue
            if not include_archived and p.archived:
                continue
            if status_filter and p.status != status_filter:
                continue
            if ql and ql not in p.display_name.lower() and ql not in p.project_id.lower():
                continue
            items.append(p)

        # Sort pinned first, then updated_utc descending, then project_id ascending
        items.sort(key=lambda x: (not x.pinned, x.updated_utc, x.project_id), reverse=False)
        # Keep deterministic descending updated_utc within pinned/unpinned groups
        pinned_items = sorted([x for x in items if x.pinned], key=lambda x: (x.updated_utc, x.project_id), reverse=True)
        other_items = sorted([x for x in items if not x.pinned], key=lambda x: (x.updated_utc, x.project_id), reverse=True)
        ordered = pinned_items + other_items

        if cursor:
            parts = cursor.split("|", 1)
            if len(parts) == 2:
                c_upd, c_pid = parts
                ordered = [x for x in ordered if (x.updated_utc, x.project_id) < (c_upd, c_pid)]

        page = ordered[:limit]
        next_cursor = f"{page[-1].updated_utc}|{page[-1].project_id}" if len(ordered) > limit and page else None
        return page, next_cursor, skipped

    def get_detail(
        self,
        project_id: str,
        *,
        is_running_cb: Callable[[str], bool],
    ) -> ProjectDetailOut:
        ws = self.resolve_dir(project_id, must_exist=True)
        running = is_running_cb(project_id)
        summary = self.summarize_project(project_id, is_running_cb=is_running_cb)
        meta = self.read_meta(ws, project_id=project_id)
        status, _, info = self.derive_status(ws, is_running=running)

        run_view = None
        if info.get("run_id"):
            run_view = RunView(
                run_id=str(info["run_id"]),
                state=str(info.get("fsm_state") or ""),
                cycle=int(info.get("cycle") or 0),
                phase_step=phase_for_state(info.get("fsm_state")),
                worker="alive" if (running or self._lock_pid_alive(ws)) else "none",
                started_utc=info.get("started_utc"),
                reason=info.get("terminal_reason") or None,
            )

        cap_usd = float(info.get("cap_usd") or 0.0)
        spent_usd = float(info.get("spent_usd") or 0.0)
        pct = round(min(100.0, (spent_usd / cap_usd) * 100.0), 1) if cap_usd > 0 else 0.0
        budget = BudgetView(
            spent_usd=spent_usd,
            cap_usd=cap_usd,
            input_tokens=int(info.get("input_tokens") or 0),
            output_tokens=int(info.get("output_tokens") or 0),
            cycles_used=int(info.get("cycle") or 0),
            cycles_cap=int(info.get("cycles_cap") or 0),
            substantive_cycles_used=int(info.get("substantive_cycles_used") or 0),
            retry_cycles_used=int(info.get("retry_cycles_used") or 0),
            wall_clock_s=round(float(info.get("wall_clock_s") or 0.0), 1),
            wall_clock_cap_s=float(info.get("wall_clock_cap_s") or 0.0),
            pct=pct,
            pending_reservations=int(info.get("pending_reservations") or 0),
        )

        verdict = info.get("verdict")
        has_model = bool(info.get("active_model_digest"))
        if running:
            sim_status = SimExportStatus(allowed=False, reason="Run is active")
        elif not has_model:
            sim_status = SimExportStatus(allowed=False, reason="No certified model yet")
        elif str(verdict or "") not in DESIGN_CERTIFIED_VERDICTS:
            sim_status = SimExportStatus(
                allowed=False,
                reason="Not certified — enable Include unverified in the Inspector",
            )
        else:
            sim_status = SimExportStatus(allowed=True, reason=None)

        bundle_ok = (not running) and status not in ("DRAFT", "UNREADABLE")

        lineage_view = None
        parent = meta.get("parent")
        if isinstance(parent, dict) and parent.get("project_id"):
            lv = verify_lineage(ws, self.root)
            lineage_view = LineageView(
                parent_project_id=str(parent["project_id"]),
                parent_task_lock_blake3=parent.get("task_lock_blake3"),
                detached=bool(parent.get("detached", False)),
                ok=lv.ok,
                detail=lv.detail,
            )

        goal = stated_goal(ws)

        def shown(lines: list[str]) -> list[str]:
            return [with_user_symbols(x, goal) for x in lines]

        return ProjectDetailOut(
            **summary.model_dump(),
            task_id=info.get("task_id"),
            regime=info.get("regime"),
            run=run_view,
            budget=budget,
            allowed_intents=list(ALLOWED_INTENTS.get(status, [])),
            export=ExportAvailability(bundle=bundle_ok, sim=sim_status),
            lineage=lineage_view,
            assumed_in_core=(shown(assumptions_in_core(ws))
                             if not running and verdict in INFEASIBILITY_VERDICTS else []),
            assumed_laws=(shown(assumed_law_texts(ws)[:24])
                          if not running and verdict in DESIGN_CERTIFIED_VERDICTS else []),
            assumed_values=shown(read_assumed_values(ws)[:40]) if not running and verdict else [],
        )

    def patch_project(
        self,
        project_id: str,
        *,
        display_name: str | None = None,
        pinned: bool | None = None,
        archived: bool | None = None,
        notes: str | None = None,
        is_running_cb: Callable[[str], bool] = lambda _: False,
    ) -> ProjectOut:
        ws = self.resolve_dir(project_id, must_exist=True)
        meta = self.read_meta(ws, project_id=project_id)
        if display_name is not None:
            meta["display_name"] = display_name.strip()[:80]
        if pinned is not None:
            meta["pinned"] = bool(pinned)
        if archived is not None:
            meta["archived"] = bool(archived)
        if notes is not None:
            meta["notes"] = notes[:1000]
        self.write_meta(ws, meta)
        return self.summarize_project(project_id, is_running_cb=is_running_cb)

    # ----------------------------------------------------------------------------------------- delete / trash
    def soft_delete(
        self,
        project_id: str,
        *,
        confirm: str,
        detach_children: bool = False,
        is_running_cb: Callable[[str], bool] = lambda _: False,
    ) -> str:
        ws = self.resolve_dir(project_id, must_exist=True)
        if confirm != project_id:
            raise ConfigError("CONFIRM_MISMATCH", "confirm query parameter must match project_id")
        if is_running_cb(project_id) or self._lock_pid_alive(ws):
            raise ConfigError("PROJECT_BUSY", "cannot delete a running project")
        if self.is_exporting(project_id):
            raise ConfigError("PROJECT_BUSY", "cannot delete a project while an export is in progress")
        children = self.children_of(project_id)
        if children and not detach_children:
            raise ArtifaxError("HAS_CHILDREN", f"project has linked revisions: {', '.join(children)}")
        if children and detach_children:
            for cid in children:
                cws = self.resolve_dir(cid, must_exist=True)
                cmeta = self.read_meta(cws, project_id=cid)
                if isinstance(cmeta.get("parent"), dict):
                    cmeta["parent"]["detached"] = True
                    self.write_meta(cws, cmeta)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        trashed_name = f"{project_id}.{stamp}"
        dst = (self.trash_dir / trashed_name).resolve()
        if not dst.is_relative_to(self.trash_dir.resolve()):
            raise ConfigError("PATH_ESCAPE", "trash destination escapes trash root")
        os.replace(ws, dst)
        with self._cache_lock:
            self._summary_cache.pop(project_id, None)
        return trashed_name

    def list_trash(self) -> list[TrashItemOut]:
        items: list[TrashItemOut] = []
        now = datetime.now(timezone.utc)
        if not self.trash_dir.is_dir():
            return items
        for entry in sorted(self.trash_dir.iterdir()):
            if not entry.is_dir() or entry.is_symlink():
                continue
            pid, _, ts = entry.name.rpartition(".")
            try:
                dt = datetime.strptime(ts, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
                age_h = round((now - dt).total_seconds() / 3600.0, 2)
                iso = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            except ValueError:
                age_h = 0.0
                iso = utc_now()
            items.append(TrashItemOut(name=entry.name, project_id=pid or entry.name, trashed_utc=iso, age_hours=age_h))
        return items

    def restore_trash(self, name: str) -> str:
        if "/" in name or "\\" in name or ".." in name:
            raise ConfigError("INVALID_PROJECT_ID", "invalid trash entry name")
        src = (self.trash_dir / name).resolve()
        if not src.is_relative_to(self.trash_dir.resolve()) or not src.is_dir() or src.is_symlink():
            raise ConfigError("PROJECT_NOT_FOUND", "trash entry not found")
        pid, _, _ = name.rpartition(".")
        pid = self.validate_id(pid)
        dst = self.resolve_dir(pid, must_exist=False)
        if dst.exists():
            raise ConfigError("PROJECT_ID_CONFLICT", f"project {pid!r} already exists")
        os.replace(src, dst)
        return pid

    def purge_trash(self, *, confirm: str, min_age_hours: float = 24.0) -> tuple[list[str], list[str]]:
        if confirm != "PURGE":
            raise ConfigError("CONFIRM_MISMATCH", "confirm must equal 'PURGE'")
        purged: list[str] = []
        kept: list[str] = []
        for item in self.list_trash():
            if item.age_hours >= min_age_hours:
                target = (self.trash_dir / item.name).resolve()
                if target.is_relative_to(self.trash_dir.resolve()) and target.is_dir():
                    shutil.rmtree(target)
                    purged.append(item.name)
            else:
                kept.append(item.name)
        return purged, kept

    # ----------------------------------------------------------------------------------------- chat persistence
    def chat_path(self, ws: Path) -> Path:
        return ws / ART / "web" / "chat_history.jsonl"

    def append_chat(
        self,
        project_id: str,
        *,
        role: str,
        intent: str,
        text: str,
        run_id: str | None = None,
        refs: dict[str, str | None] | None = None,
        cost_usd: float = 0.0,
    ) -> ChatEntryOut:
        ws = self.resolve_dir(project_id, must_exist=True)
        cp = self.chat_path(ws)
        cp.parent.mkdir(parents=True, exist_ok=True)
        safe_text = redact_secrets(text[:16000])
        with self._cache_lock:
            seq = 1
            if cp.is_file():
                try:
                    if cp.stat().st_size > MAX_CHAT_BYTES:
                        lines = cp.read_text(encoding="utf-8", errors="replace").splitlines()
                        half = len(lines) // 2
                        cp.with_name("chat_history.1.jsonl").write_text(
                            "\n".join(lines[:half]) + "\n", encoding="utf-8", newline="\n"
                        )
                        cp.write_text("\n".join(lines[half:]) + "\n", encoding="utf-8", newline="\n")
                    lines = cp.read_text(encoding="utf-8", errors="replace").splitlines()
                    if lines:
                        last = json.loads(lines[-1])
                        seq = int(last.get("seq", len(lines))) + 1
                except (OSError, ValueError):
                    seq = 1
            entry = ChatEntryOut(
                seq=seq,
                ts=utc_now(),
                role=role,  # type: ignore[arg-type]
                intent=intent,  # type: ignore[arg-type]
                text=safe_text,
                run_id=run_id,
                refs=refs or {},
                cost_usd=round(float(cost_usd), 6),
            )
            raw = (json.dumps({"schema": "artifax.web.chat.v1", **entry.model_dump()}, sort_keys=True) + "\n").encode(
                "utf-8"
            )
            fd = os.open(cp, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
            try:
                os.write(fd, raw)
                os.fsync(fd)
            finally:
                os.close(fd)
        return entry

    def get_chat(self, project_id: str, *, after: int = 0, limit: int = 200) -> tuple[list[ChatEntryOut], bool]:
        ws = self.resolve_dir(project_id, must_exist=True)
        cp = self.chat_path(ws)
        if not cp.is_file():
            return [], False
        entries: list[ChatEntryOut] = []
        for line in cp.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                raw = json.loads(line)
                raw.pop("schema", None)
                e = ChatEntryOut.model_validate(raw)
                if e.seq > after:
                    entries.append(e)
            except (ValueError, TypeError):
                continue
        limit = max(1, min(int(limit), 200))
        has_more = len(entries) > limit
        return entries[:limit], has_more
