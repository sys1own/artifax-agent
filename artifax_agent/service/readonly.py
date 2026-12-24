"""Read-only workspace queries, zero-LLM audit, simulator probe and source emission (Layer 5, headless)."""
from __future__ import annotations

import contextlib
import hashlib
import json
import re
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Iterator, Literal, Mapping

from ..schemas.errors import ArtifaxError, ConfigError
from ..schemas.engine_contract import RESERVED_SYMBOLS, display_symbols, with_user_symbols
from . import ART, DB_NAME, LEDGER_NAME

__all__ = [
    "open_db",
    "latest_run",
    "active_ir",
    "status_doc",
    "audit_workspace",
    "integrity_failures",
    "state_integrity",
    "pareto_doc",
    "stated_goal",
    "probe_build_dir",
    "probe_point",
    "reading",
    "emit_sim_files",
    "find_built_simulator",
]

_SEAM_DIR_NAME = "fal" + "sum"


def open_db(ws: Path, *, read_only: bool) -> Any:
    """Open StateDB for a workspace."""
    from ..storage.state_db import StateDB

    path = Path(ws) / ART / DB_NAME
    if read_only and not path.is_file():
        raise ConfigError("NO_RUN_IN_WORKSPACE", "no artifax state database in this workspace")
    return StateDB(path, read_only=read_only)


@contextlib.contextmanager
def reading(ws: Path) -> Iterator[Any]:
    """A database view that adds nothing to the workspace. Merely opening a settled WAL database creates `-wal`/`-shm`
    files beside it, so when no unwritten log exists (nothing is writing) a private copy is read instead."""
    from ..storage.state_db import StateDB

    source = Path(ws) / ART / DB_NAME
    log = source.with_name(source.name + "-wal")
    if not source.is_file() or (log.is_file() and log.stat().st_size):
        db = open_db(ws, read_only=True)
        try:
            yield db
        finally:
            db.close()
        return
    with tempfile.TemporaryDirectory(prefix="artifax-read-", ignore_cleanup_errors=True) as tmp:
        copy = Path(tmp) / DB_NAME
        copy.write_bytes(source.read_bytes())
        db = StateDB(copy, read_only=True)
        try:
            yield db
        finally:
            db.close()


def latest_run(db: Any) -> Any:
    """Return the latest runs row or raise ConfigError(NO_RUN_IN_WORKSPACE)."""
    row = db.query_one("SELECT * FROM runs ORDER BY started_at_utc DESC, rowid DESC LIMIT 1")
    if row is None:
        raise ConfigError("NO_RUN_IN_WORKSPACE", "run `artifax run` first")
    return row


def active_ir(db: Any, row: Any) -> Any:
    """Return the active SystemModelIR or raise ConfigError(NO_ACTIVE_MODEL)."""
    from ..composition.tx_store import TxStore

    ir = TxStore(db, row["run_id"]).active()
    if ir is None:
        raise ConfigError("NO_ACTIVE_MODEL", "no certified SystemModelIR has been committed yet")
    return ir


def status_doc(ws: Path) -> dict[str, Any]:
    """Read-only status document matching `artifax status` JSON."""
    db = open_db(ws, read_only=True)
    try:
        row = latest_run(db)
        ctx = json.loads(row["fsm_context_json"] or "{}")
        spend = db.query_one(
            "SELECT COALESCE(SUM(CASE WHEN status IN ('PENDING','CRASH_CHARGED') THEN reserved_cost_usd ELSE actual_cost_usd "
            "END),0) AS usd, COUNT(*) AS n FROM budget_reservations WHERE run_id=? AND status != 'CANCELLED'",
            (row["run_id"],),
        )
        limits = json.loads(row["budget_limits_json"] or "{}")
        cycles = [
            dict(r)
            for r in db.query(
                "SELECT cycle_id, phase, falsum_verdict, outcome, hypervolume, cost_usd "
                "FROM cycles WHERE run_id=? ORDER BY cycle_id",
                (row["run_id"],),
            )
        ]
        return {
            "run_id": row["run_id"],
            "fsm_state": row["fsm_state"],
            "cycle": row["current_cycle"],
            "terminal_verdict": row["terminal_verdict"],
            "task_lock_digest": row["task_lock_digest"],
            "active_model_digest": row["active_model_digest"],
            "spend_usd": round(float(spend["usd"]), 6),
            "reservations": int(spend["n"]),
            "max_cost_usd": limits.get("max_cost_usd"),
            "certified_bounds": ctx.get("certified_bounds") or {},
            "cycles": cycles,
        }
    finally:
        db.close()


@contextlib.contextmanager
def _vault_view(seam_root: Path, run_ids: list[str]) -> Iterator[Path]:
    """Root under which the vault is laid out as the verifier expects (`<root>/.hypo/research_vault/<run>`).

    A workspace restored from a bundle carries the portable layout `<root>/research_vault/<run>` (the archive writer drops
    `.hypo` segments); expose it through a temporary symlink view so the audit verifies the very same bytes."""
    native = seam_root / ".hypo" / "research_vault"
    portable = seam_root / "research_vault"
    if run_ids and not all((native / r).is_dir() for r in run_ids) and all((portable / r).is_dir() for r in run_ids):
        with tempfile.TemporaryDirectory(prefix="artifax-vault-view-") as tmp:
            (Path(tmp) / ".hypo").mkdir()
            (Path(tmp) / ".hypo" / "research_vault").symlink_to(portable.resolve(), target_is_directory=True)
            yield Path(tmp)
        return
    yield seam_root


def _locked_nothing(ws: Path, db: Any, row: Any) -> bool:
    """A run stopped before INIT_LOCK sealed anything: no TaskSpec, and no other trace that one ever existed. A sealed
    workspace with its TaskSpec blanked still has a manifest, dossier, cycle, verdict or snapshot and is audited in full."""
    from ..docs_writer.reporter import DOSSIER, MANIFEST

    if row["task_lock_digest"] != "0" * 64 or (row["task_spec_json"] or "") != "{}" or row["terminal_verdict"] \
            or int(row["current_cycle"] or 0) or row["active_model_digest"]:
        return False
    if (ws / ART / MANIFEST).exists() or (ws / DOSSIER).exists() or (ws / ART / _SEAM_DIR_NAME).is_dir() \
            and any((ws / ART / _SEAM_DIR_NAME).iterdir()):
        return False
    # INIT_LOCK records its own cycle-0 diagnostics (a clamped or truncated call); only a later cycle proves a lock
    return not db.query("SELECT 1 FROM diagnostics WHERE run_id=? AND cycle_id > 0 LIMIT 1", (row["run_id"],)) \
        and not db.query("SELECT 1 FROM terminal_certificates WHERE run_id=? LIMIT 1", (row["run_id"],)) \
        and not _snapshots(db, row["run_id"])


def _snapshots(db: Any, run_id: str) -> list[str]:
    from ..composition.tx_store import TxStore

    return list(TxStore(db, run_id).history())


def _sqlite_spend(db: Any) -> float:
    return float(db.query_one(
        "SELECT COALESCE(SUM(CASE WHEN status IN ('PENDING','CRASH_CHARGED') THEN reserved_cost_usd ELSE actual_cost_usd "
        "END),0) AS u FROM budget_reservations WHERE status != 'CANCELLED'")["u"])


def never_locked(ws: Path) -> bool:
    """True for a workspace whose latest run stopped before its task was locked: there is nothing to resume."""
    try:
        db = open_db(Path(ws), read_only=True)
    except (ArtifaxError, OSError):
        return False
    try:
        return _locked_nothing(Path(ws), db, latest_run(db))
    except (ArtifaxError, OSError, KeyError):
        return False
    finally:
        db.close()


#: audit check name -> the integrity code reported when it fails
STATE_INTEGRITY_CODES = {"fsm_state_0x16": "STATE_TAMPERED", "terminal_verdict_0x16": "VERDICT_TAMPERED",
                         "pareto_front_0x16": "PARETO_TAMPERED"}


def state_integrity(db: Any, row: Any, manifest: Mapping[str, Any]) -> tuple[dict[str, bool], bool]:
    """Compare the run state, verdict and Pareto rows in SQLite with the sealed manifest.

    Returns `(checks, pareto_sealed)`. The comparison applies once either side claims a terminal outcome: a run that has
    not ended has legitimately moved past its last seal, and it claims nothing yet. A manifest written before the front
    digest existed yields `pareto_sealed=False`: the rows stay readable, but nothing vouches for them."""
    from ..control.fsm import TERMINAL_STATES
    from ..storage.run_manifest import pareto_digest

    checks: dict[str, bool] = {}
    sealed = "pareto_digest" in manifest
    claims = (row["fsm_state"], manifest.get("fsm_state"))
    if row["terminal_verdict"] or manifest.get("terminal_verdict") or any(s in TERMINAL_STATES for s in claims):
        checks["fsm_state_0x16"] = manifest.get("fsm_state") == row["fsm_state"]
        checks["terminal_verdict_0x16"] = manifest.get("terminal_verdict") == row["terminal_verdict"] \
            and (not row["terminal_verdict"] or row["terminal_verdict"] == row["fsm_state"])
        if sealed:
            checks["pareto_front_0x16"] = manifest["pareto_digest"] == pareto_digest(db, row["run_id"],
                                                                                     manifest.get("active_model_digest"))
    return checks, sealed


def integrity_failures(ws: Path, db: Any, row: Any) -> list[str]:
    """Cheap subset of the audit for status views: manifest seal, run state, verdict and Pareto rows. Names what fails."""
    from ..storage.run_manifest import read_manifest, verify_manifest_seal

    try:
        man = read_manifest(Path(ws) / ART / "run_manifest.json")
    except (OSError, ValueError):
        return ["run_manifest_0x16"]
    if man is None:     # a certified claim always has a manifest; an unfinished run may not have sealed one yet
        return ["run_manifest_0x16"] if str(row["terminal_verdict"] or "").endswith("_CERTIFIED") else []
    if not verify_manifest_seal(man):
        return ["run_manifest_0x16"]
    checks, _sealed = state_integrity(db, row, man)
    return [k for k, ok in checks.items() if not ok]


def audit_workspace(ws: Path) -> dict[str, Any]:
    """Recompute every seal and hash chain in the workspace; zero network, zero LLM."""
    from ..composition.system_ir import verify_system_ir_seal, verify_task_lock
    from ..composition.tx_store import TxStore
    from ..composition.vault_admission import verify_bundle_integrity
    from ..consistency.infeasibility import InfeasibilityCertificate, verify_certificate
    from ..consistency.pipeline import verify_audit_seal
    from ..docs_writer.reporter import DOSSIER, MANIFEST
    from ..governance.budget_governor import ledger_spend
    from ..governance.refutation_ledger import RefutationLedger
    from ..schemas.consistency import ConsistencyAuditReport
    from ..schemas.task_spec import TaskSpec
    from ..storage.billing_ledger import BillingLedger
    from ..storage.run_manifest import file_digest, read_manifest, verify_manifest_seal

    ws = Path(ws)
    snapshot = ws / ART / "state" / "workspace_state.snapshot.sqlite"
    if not (ws / ART / DB_NAME).is_file() and snapshot.is_file():     # an unpacked bundle.zip
        from ..storage.state_db import StateDB

        db = StateDB(snapshot, read_only=True)
    else:
        db = open_db(ws, read_only=True)
    try:
        row = latest_run(db)
        rid = row["run_id"]
        checks: dict[str, Any] = {}
        task = None
        if _locked_nothing(ws, db, row):
            ledger = BillingLedger(ws / ART / LEDGER_NAME)
            chain_ok, why = ledger.verify_chain()
            led = ledger_spend(ws / ART / LEDGER_NAME)
            sql_usd = _sqlite_spend(db)
            checks["billing_ledger_chain"] = chain_ok
            checks["billing_ledger_matches_sqlite"] = abs(led["usd"] - sql_usd) <= 1e-9 + 1e-9 * abs(sql_usd)
            return {"run_id": rid, "verdict": None, "sealed": False, "state": "INTERRUPTED_BEFORE_LOCK",
                    "passed": all(checks.values()), "checks": checks, "vault_runs": 0, "snapshots": 0,
                    "consistency_audits": 0, "ledger_spend_usd": round(led["usd"], 6),
                    "sqlite_spend_usd": round(sql_usd, 6), "detail": {"ledger": why if not chain_ok else "", "vault": ""},
                    "task_lock_blake3": row["task_lock_digest"], "manifest_blake3": None, "epistemic_scope": None}
        try:
            task = TaskSpec.model_validate_json(row["task_spec_json"])
            checks["task_lock_0x10"] = verify_task_lock(task) and task.task_lock_blake3 == row["task_lock_digest"]
        except ValueError:
            checks["task_lock_0x10"] = False
        store = TxStore(db, rid)
        snaps = store.history()
        checks["model_snapshots_0x11"] = all(verify_system_ir_seal(store.load(d)) for d in snaps)
        audits = [
            ConsistencyAuditReport.model_validate_json(r["payload_json"])
            for r in db.query(
                "SELECT payload_json FROM diagnostics WHERE run_id=? AND kind='CONSISTENCY_AUDIT'", (rid,)
            )
        ]
        checks["consistency_audits_0x14"] = all(verify_audit_seal(a) for a in audits)
        checks["refutation_ledger_0x15"] = RefutationLedger(db, rid).verify()
        certs = db.query("SELECT certificate_blake3, payload_json FROM terminal_certificates WHERE run_id=?", (rid,))
        cert_ok = True
        for c in certs:
            p = json.loads(c["payload_json"])
            p.pop("schema_version", None)
            cert_ok &= verify_certificate(
                InfeasibilityCertificate(
                    **{**p, "mus": tuple(p["mus"]), "mus_expressions": tuple(p["mus_expressions"]),
                       "assumed_premises": tuple(p.get("assumed_premises") or ())},
                    certificate_blake3=c["certificate_blake3"],
                )
            )
        checks["infeasibility_certificates_0x17"] = cert_ok
        ledger = BillingLedger(ws / ART / LEDGER_NAME)
        chain_ok, why = ledger.verify_chain()
        checks["billing_ledger_chain"] = chain_ok
        sql_usd = _sqlite_spend(db)
        led = ledger_spend(ws / ART / LEDGER_NAME)
        checks["billing_ledger_matches_sqlite"] = abs(led["usd"] - sql_usd) <= 1e-9 + 1e-9 * abs(sql_usd)
        man = read_manifest(ws / ART / MANIFEST)
        pareto_sealed = False
        if man is not None:
            state_checks, pareto_sealed = state_integrity(db, row, man)
            checks.update(state_checks)
        checks["run_manifest_0x16"] = (
            man is not None
            and verify_manifest_seal(man)
            and man.get("task_lock_digest") == row["task_lock_digest"]
            and man.get("dossier_digest") == file_digest(ws / DOSSIER)
            and man.get("active_model_digest") == row["active_model_digest"]
        )
        vault_runs = sorted(
            set((man or {}).get("vault_run_ids") or ())
            | set(json.loads(row["fsm_context_json"] or "{}").get("vault_runs") or ())
        )
        vault_ok, vault_err = True, ""
        with _vault_view(ws / ART / _SEAM_DIR_NAME, vault_runs) as vault_root:
            for vr in vault_runs:
                try:
                    verify_bundle_integrity(vault_root, vr)
                except ArtifaxError as exc:
                    vault_ok, vault_err = False, f"{vr}: {exc.code}"
                    break
        checks["vault_bundles_blake3"] = vault_ok
        # every certified physical limit of the problem-space map points at a vault run / sealed certificate that exists in this
        # workspace (additive: a workspace without a map, or without limits, passes)
        ps_ok = True
        ps_raw = (json.loads(row["fsm_context_json"] or "{}").get("problem_space") or {}).get("bottlenecks") or {}
        for st in ps_raw.values():
            lim = st.get("limit") if st.get("status") == "PHYSICAL_LIMIT_CERTIFIED" else None
            if not lim:
                continue
            if lim.get("kind") == "INFEASIBILITY_0X17":
                ps_ok &= any(c["certificate_blake3"] == lim.get("certificate_blake3") for c in certs)
            else:
                ps_ok &= bool(lim.get("vault_run_id")) and lim["vault_run_id"] in vault_runs
        checks["problem_space_pointers"] = ps_ok
        used_shbt_digest = (man or {}).get("shbt_pack_blake3") or (
            task.shbt_pack_blake3 if (checks["task_lock_0x10"] and task is not None) else None
        )
        if used_shbt_digest or (man or {}).get("epistemic_scope") == "CONDITIONAL_SHBT_MODEL":
            from ..extensions.shbt.loader import verify_shbt_pack_seal

            try:
                shbt_man = verify_shbt_pack_seal()
                checks["shbt_pack_0x18"] = bool(used_shbt_digest) and shbt_man.pack_blake3 == used_shbt_digest
            except ArtifaxError:
                checks["shbt_pack_0x18"] = False
        return {
            "run_id": rid,
            "verdict": row["terminal_verdict"],
            "passed": all(bool(v) for v in checks.values()),
            "integrity_codes": [code for name, code in STATE_INTEGRITY_CODES.items() if checks.get(name) is False],
            "pareto_front_sealed": pareto_sealed,
            "warnings": [] if pareto_sealed or man is None else
                        ["Pareto front is UNSEALED: this manifest predates the front digest, so the stored rows are "
                         "readable but not verified"],
            "checks": checks,
            "vault_runs": len(vault_runs),
            "snapshots": len(snaps),
            "consistency_audits": len(audits),
            "ledger_spend_usd": round(led["usd"], 6),
            "sqlite_spend_usd": round(sql_usd, 6),
            "detail": {"ledger": why if not chain_ok else "", "vault": vault_err},
            "task_lock_blake3": row["task_lock_digest"],
            "manifest_blake3": (man or {}).get("manifest_blake3"),
            "epistemic_scope": (man or {}).get("epistemic_scope")
            or (task.epistemic_scope if task is not None else None),
        }
    finally:
        db.close()


def stated_goal(ws: Path) -> str:
    """The directive the latest run of this workspace was locked from ("" when there is none)."""
    try:
        with reading(ws) as db:
            return str(json.loads(latest_run(db)["task_spec_json"] or "{}").get("raw_goal_text") or "")
    except Exception:  # noqa: BLE001 - presentation only; an unreadable workspace is reported by its own readers
        return ""


def pareto_doc(ws: Path) -> dict[str, Any]:
    """Read-only stored Pareto front + design-variable/objective metadata."""
    from ..schemas.task_spec import TaskSpec

    with reading(ws) as db:
        row = latest_run(db)
        task = None
        try:
            task = TaskSpec.model_validate_json(row["task_spec_json"])
        except ValueError:
            task = None
        try:
            ir = active_ir(db, row)
        except ConfigError:
            ir = None
        front: list[dict[str, Any]] = []
        if ir is not None:
            for r in db.query(
                "SELECT point_idx, design_vars_json, objectives_json, slacks_json "
                "FROM pareto_frontier WHERE run_id=? AND model_blake3=? ORDER BY point_idx",
                (row["run_id"], ir.model_blake3),
            ):
                front.append(
                    {
                        "point_idx": int(r["point_idx"]),
                        "design": json.loads(r["design_vars_json"]),
                        "objectives": json.loads(r["objectives_json"]),
                        "slacks": json.loads(r["slacks_json"]),
                    }
                )
        dvs = (
            [{"name": d.name, "unit": d.unit_expr, "lo": d.lo, "hi": d.hi} for d in ir.design_variables]
            if ir is not None
            else (
                [{"name": d.name, "unit": d.unit_expr, "lo": d.lo, "hi": d.hi} for d in task.design_variables]
                if task is not None
                else []
            )
        )
        objs = (
            [
                {
                    "id": o.objective_id,
                    "metric": o.metric_port,
                    "direction": o.direction,
                    "unit": o.unit_expr,
                    "target": o.target_value,
                }
                for o in task.objectives
            ]
            if task is not None
            else []
        )
        return {
            "model_blake3": ir.model_blake3 if ir is not None else None,
            "has_model": ir is not None,
            "design_variables": dvs,
            "display_symbols": display_symbols([d["name"] for d in dvs] + [o["metric"] for o in objs],
                                               task.raw_goal_text if task is not None else ""),
            "objectives": objs,
            "points": front,
            "audit_failed": bool(integrity_failures(ws, db, row)),
            "epistemic_scope": (
                ir.epistemic_scope
                if ir is not None
                else (task.epistemic_scope if task is not None else "STANDARD_PHYSICS")
            ),
        }


def find_built_simulator(ws: Path) -> Path | None:
    """Locate an already-built simulator binary under `.artifax/sim_workspace/` without building."""
    sim_root = Path(ws) / ART / "sim_workspace"
    if not sim_root.is_dir():
        return None
    return _built_binary(sim_root, sim_root / "cli")


def _built_binary(*build_dirs: Path) -> Path | None:
    for sub in build_dirs:
        stamp_path = sub / ".artifax_build_stamp.json"
        if stamp_path.is_file():
            try:
                stamp = json.loads(stamp_path.read_text(encoding="utf-8"))
                exe = sub / stamp["binary"]
                if exe.is_file():
                    return exe
            except (OSError, ValueError, KeyError):
                pass
    return None


def probe_build_dir(ws: Path, model_blake3: str) -> Path:
    """Where `probe` and `simulate` compile a missing simulator: a private cache in the OS temp directory, never inside the workspace
    (a certified project's file tree stays byte-for-byte what was certified)."""
    getuid = getattr(os, "getuid", None)
    base = Path(tempfile.gettempdir()) / f"artifax-probe-{getuid() if getuid else 'user'}"
    base.mkdir(mode=0o700, exist_ok=True)
    info = base.lstat()
    if base.is_symlink() or (getuid and (info.st_uid != getuid() or info.st_mode & 0o022)):
        base = Path(tempfile.mkdtemp(prefix="artifax-probe-"))     # someone else's directory is never executed from
    key = hashlib.sha256(f"{Path(ws).resolve()}|{model_blake3}".encode("utf-8")).hexdigest()[:16]
    return base / key


def design_variable_name(typed: str, known: Any) -> str:
    """The locked name behind a typed one. A name the verifier reserves (`t`) is locked as `t_var`; the user still types
    their own symbol. Anything else unknown is refused with the variables there are."""
    if typed in known:
        return typed
    if typed in RESERVED_SYMBOLS:
        renamed = [n for n in known if re.fullmatch(rf"{typed}_var\d*", n)]
        if len(renamed) == 1:
            return renamed[0]
    raise ConfigError("UNKNOWN_DESIGN_VARIABLE", f"{typed} is not a design variable of this project. It has: "
                      f"{', '.join(known)}.")


def probe_point(
    ws: Path,
    point: Mapping[str, float],
    *,
    allow_out_of_bounds: bool = False,
    allow_build: bool = True,
    cargo_target_dir: Path | None = None,
    timeout_s: float = 20.0,
) -> dict[str, Any]:
    """Zero-LLM point probe on the compiled simulator."""
    from ..schemas.task_spec import TaskSpec
    from ..sim.cargo_driver import build_simulator, run_simulator

    started = time.monotonic()
    with reading(ws) as db:
        row = latest_run(db)
        ir = active_ir(db, row)        # before the task: a run still locking has neither, and says so
        task = TaskSpec.model_validate_json(row["task_spec_json"])

    dv_by_name = {d.name: d for d in ir.design_variables}
    full_point = {d.name: 0.5 * (d.lo + d.hi) for d in ir.design_variables}
    out_of_bounds: list[str] = []
    given: set[str] = set()
    for typed, v in point.items():
        try:
            k = design_variable_name(typed, dv_by_name)
        except ConfigError as exc:      # the variables are listed back under the names the user wrote
            raise ConfigError(exc.code, with_user_symbols(exc.message, task.raw_goal_text)) from None
        given.add(k)
        fv = float(v)
        dv = dv_by_name[k]
        if fv < dv.lo or fv > dv.hi:
            out_of_bounds.append(k)
        full_point[k] = fv
    if out_of_bounds and not allow_out_of_bounds:
        raise ConfigError(
            "POINT_OUT_OF_BOUNDS",
            f"design variable(s) outside locked bounds: "
            f"{with_user_symbols(', '.join(sorted(out_of_bounds)), task.raw_goal_text)}",
        )

    binary = find_built_simulator(ws)
    if binary is None:
        cache = probe_build_dir(ws, ir.model_blake3)
        if allow_build:
            binary = build_simulator(ir, cache, target_dir=cargo_target_dir).binary     # reuses an unchanged build
        else:
            binary = _built_binary(cache)
        if binary is None:
            raise ConfigError("SIM_NOT_BUILT_YET", "simulator binary has not been compiled yet")

    raw = run_simulator(binary, {"cmd": "probe", "points": [full_point]}, timeout_s=timeout_s)
    results = raw.get("results") if isinstance(raw, dict) else None
    pr = results[0] if isinstance(results, list) and results else raw
    status_str = str(pr.get("status", "UNKNOWN"))
    objectives = {str(k): float(v) for k, v in (pr.get("objectives") or {}).items()}
    c_vals = pr.get("constraints") or {}
    slacks = pr.get("slacks") or {}
    thresholds = pr.get("thresholds") or {}
    c_spec_by_id = {c.constraint_id: c for c in task.constraints}
    constraints_out = []
    for cid, val in c_vals.items():
        spec = c_spec_by_id.get(cid)
        slack = float(slacks.get(cid, 0.0))
        constraints_out.append(
            {
                "id": str(cid),
                "metric": spec.metric_port if spec else str(cid),
                "comparator": spec.comparator if spec else "<=",
                "value": float(val),
                "rhs": float(thresholds.get(cid, spec.threshold if (spec and spec.threshold is not None) else 0.0)),
                "margin": slack,
                "passed": slack >= 0.0,
                "unit": spec.unit_expr if spec else "1",
            }
        )
    profile = task.physics_profile
    badge = "SHBT" if profile == "SHBT_EXTENDED" else ("AUTO" if profile == "AUTO_FRONTIER" else "STD")
    eff_scope = ir.epistemic_scope or task.epistemic_scope
    missing = sorted(o.objective_id for o in task.objectives if o.objective_id not in objectives)
    missing_k = sorted(k.constraint_id for k in task.constraints if k.constraint_id not in constraints_out_ids(constraints_out))
    incomplete = bool(missing or missing_k)
    return {
        "ok": status_str == "CertifiedInDomain",
        "eval_status": status_str,
        "incomplete_model": incomplete,
        "incomplete_reason": ("model is incomplete: no certified output for " + ", ".join(
            [f"objective {m}" for m in missing] + [f"constraint {m}" for m in missing_k])) if incomplete else "",
        "objectives": objectives,
        "constraints": constraints_out,
        "fidelity": status_str,
        "badge": badge,
        "conditional_shbt": eff_scope == "CONDITIONAL_SHBT_MODEL",
        "out_of_bounds": sorted(out_of_bounds),
        "display_symbols": display_symbols([*full_point, *(c["metric"] for c in constraints_out)], task.raw_goal_text),
        "point": full_point,
        "defaulted": sorted(set(full_point) - given),
        "elapsed_ms": int((time.monotonic() - started) * 1000),
        "tokens": 0,
        "model_blake3": ir.model_blake3,
        "raw": raw,
    }


def constraints_out_ids(rows: Any) -> set[str]:
    return {str(r.get("id")) for r in rows}


def emit_sim_files(ir: Any, lang: Literal["rust", "python", "cpp20"]) -> dict[str, str]:
    """Emit standalone simulator source files as a {rel_path: text} dict."""
    from ..sim.cpp20_exporter import emit_cpp20
    from ..sim.py_oracle import emit_oracle
    from ..sim.rust_emitter import emit_crate, runtime_crate_dir

    if lang == "rust":
        files = emit_crate(ir, vendored=True)
        rt = runtime_crate_dir()
        files["runtime/Cargo.toml"] = (rt / "Cargo.toml").read_text(encoding="utf-8")
        for f in sorted((rt / "src").glob("*.rs")):
            files[f"runtime/src/{f.name}"] = f.read_text(encoding="utf-8")
        return files
    if lang == "python":
        return emit_oracle(ir)
    if lang == "cpp20":
        return emit_cpp20(ir)
    raise ConfigError("UNSUPPORTED_EXPORT_LANG", str(lang))
