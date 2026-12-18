"""`artifax` command line (Layer 5).

stdout carries exactly one machine-readable JSON document per command (or nothing, for `run`/`resume` beyond the final
summary); every human progress line goes to stderr. Exit codes are deterministic:

    0 certified success | 2 definitive infeasibility | 3 budget exhausted | 4 stalled circuit breaker
    5 CLI or configuration error | 6 integrity or tamper error | 7 sandbox or toolchain error
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import uuid
from pathlib import Path
from typing import Any, Sequence

from .schemas.budget import BudgetLimits, ModelPricingRate
from .schemas.falsum_envelope import BudgetExceededAbort
from .schemas.errors import (
    TERMINAL_VERDICT_EXIT, ArtifaxError, ConfigError, ExitCode, IntegrityError,
)

__all__ = ["main", "build_parser", "draft_to_task_spec"]

ART = ".artifax"
DB_NAME = "workspace_state.sqlite"
LEDGER_NAME = "billing_ledger.jsonl"
LOCK_NAME = "run.lock"


# ------------------------------------------------------------------------------------------------- helpers
def _out(doc: Any) -> None:
    sys.stdout.write(json.dumps(doc, indent=1, sort_keys=True, default=str) + "\n")
    sys.stdout.flush()


def _err(msg: str) -> None:
    print(f"[artifax] {msg}", file=sys.stderr)


def _ws(args: argparse.Namespace) -> Path:
    return Path(args.workspace).resolve()


def _q7(unit: str) -> tuple[int, int, int, int, int, int, int]:
    from hypo_verify.ir.units import UnitError, parse_unit
    try:
        dim = parse_unit(unit).dim
    except (UnitError, ValueError) as exc:
        raise ConfigError("TASK_UNIT_UNPARSEABLE", f"{unit!r}: {exc}") from exc
    if any(getattr(d, "denominator", 1) != 1 for d in dim):
        raise ConfigError("TASK_UNIT_FRACTIONAL_DIMENSION", unit)
    return tuple(int(d) for d in dim)  # type: ignore[return-value]


def draft_to_task_spec(draft: Any, goal_text: str, *, physics_profile: str = "STANDARD",
                       epistemic_scope: str = "STANDARD_PHYSICS", shbt_pack_blake3: str | None = None) -> Any:
    """Deterministically lock a TaskSpecDraft: exact SI signatures via Falsum unit algebra, sealed under 0x10."""
    from .composition.system_ir import lock_task_spec
    from .schemas.task_spec import DesignVariableSpec, ObjectiveSpec, SystemConstraintSpec

    for dv in draft.design_variables:
        if not (math.isfinite(dv.lo) and math.isfinite(dv.hi) and dv.lo < dv.hi):
            raise ConfigError("TASK_DESIGN_BOX_INVALID", dv.name)
    task = lock_task_spec(
        task_id=draft.task_id, raw_goal_text=goal_text[:4000], physical_regime=draft.physical_regime,
        required_subsystems=tuple(draft.required_subsystems),
        global_constants={c.name: (float(c.value), c.unit_expr, _q7(c.unit_expr)) for c in draft.global_constants},
        design_variables=tuple(DesignVariableSpec(name=d.name, unit_expr=d.unit_expr, si_dim_q7=_q7(d.unit_expr),
                                                  lo=d.lo, hi=d.hi) for d in draft.design_variables),
        objectives=tuple(ObjectiveSpec(objective_id=o.objective_id, metric_port=o.metric_port, direction=o.direction,
                                       unit_expr=o.unit_expr, target_value=o.target_value,
                                       hypervolume_ref=o.hypervolume_ref) for o in draft.objectives),
        constraints=tuple(SystemConstraintSpec(constraint_id=k.constraint_id, description=k.description,
                                               metric_port=k.metric_port, comparator=k.comparator, threshold=k.threshold,
                                               rhs_expr=(k.rhs_expr.strip() if k.rhs_expr else None),
                                               unit_expr=k.unit_expr, si_dim_q7=_q7(k.unit_expr))
                          for k in draft.constraints),
        physics_profile=physics_profile, epistemic_scope=epistemic_scope, shbt_pack_blake3=shbt_pack_blake3)
    _validate_symbolic_constraints(task)
    return task


def _validate_symbolic_constraints(task: Any) -> None:
    """Fail-closed lock-time check of every symbolic `rhs_expr`: parse (Falsum Pratt parser), allowed vocabulary, and
    exact Q^7 dimension + unit scale against the constraint wherever every symbol is already a locked variable/constant.
    Symbols that only a future component can supply are re-checked by the Level 1 gate when it appears."""
    from .composition.rhs_expr import RhsError, validate_rhs_for_task
    try:
        validate_rhs_for_task(task)
    except RhsError as exc:
        raise ConfigError(exc.code, exc.message) from exc


def _load_pricing(path: str | None) -> dict[str, ModelPricingRate]:
    src = path or os.environ.get("ARTIFAX_PRICING_FILE")
    if not src:
        return {}
    p = Path(src)
    if not p.is_file():
        raise ConfigError("PRICING_FILE_MISSING", str(p.name))
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        items = raw.items() if isinstance(raw, dict) else ((r["model_id"], r) for r in raw)
        return {mid: ModelPricingRate.model_validate({"model_id": mid, **{k: v for k, v in r.items() if k != "model_id"}})
                for mid, r in items}
    except (ValueError, KeyError, TypeError) as exc:
        raise ConfigError("PRICING_FILE_INVALID", str(exc)[:200]) from exc


def _limits(args: argparse.Namespace) -> BudgetLimits:
    kw: dict[str, Any] = {}
    for flag, field_name in (("max_cost_usd", "max_cost_usd"), ("max_cycles", "max_cycles"),
                             ("max_wall_clock_s", "max_wall_clock_s"), ("max_input_tokens", "max_total_input_tokens"),
                             ("max_output_tokens", "max_total_output_tokens"),
                             ("max_tokens_per_cycle", "max_tokens_per_cycle")):
        v = getattr(args, flag, None)
        if v is not None:
            kw[field_name] = v
    try:
        return BudgetLimits(**kw)
    except ValueError as exc:
        raise ConfigError("BUDGET_LIMITS_INVALID", str(exc)[:200]) from exc


class _RunLock:
    """Exclusive writer lock for run/resume (status, simulate, export-sim and audit only read)."""

    def __init__(self, art: Path) -> None:
        self.path = art / LOCK_NAME
        self.fd: int | None = None

    def __enter__(self) -> "_RunLock":
        try:
            self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError as exc:
            raise ConfigError("WORKSPACE_LOCKED", "another artifax run/resume holds this workspace "
                              f"(remove {ART}/{LOCK_NAME} if no run is alive)") from exc
        os.write(self.fd, str(os.getpid()).encode("ascii"))
        return self

    def __exit__(self, *exc: Any) -> None:
        if self.fd is not None:
            os.close(self.fd)
        self.path.unlink(missing_ok=True)


def _latest_run(db: Any) -> Any:
    row = db.query_one("SELECT * FROM runs ORDER BY started_at_utc DESC, rowid DESC LIMIT 1")
    if row is None:
        raise ConfigError("NO_RUN_IN_WORKSPACE", "run `artifax run` first")
    return row


def _open_db(ws: Path, *, read_only: bool) -> Any:
    from .storage.state_db import StateDB
    path = ws / ART / DB_NAME
    if read_only and not path.is_file():
        raise ConfigError("NO_RUN_IN_WORKSPACE", "no artifax state database in this workspace")
    return StateDB(path, read_only=read_only)


# ---------------------------------------------------------------------------------------------- run/resume
def _assemble(ws: Path, db: Any, run_row: Any, args: argparse.Namespace, pricing: dict[str, ModelPricingRate]):
    from .control.fsm import ArtifaxFSM
    from .control.llm_agent import OuterLLMAgent, resolve_tier_config
    from .docs_writer.reporter import DocsReporter
    from .falsum_seam.client import FalsumSeam
    from .governance.budget_governor import BudgetGovernor
    from .schemas.task_spec import TaskSpec
    from .storage.billing_ledger import BillingLedger

    tiers = resolve_tier_config(provider=args.provider, reasoning_model=args.reasoning_model,
                                fast_model=args.fast_model)
    for m in (tiers.reasoning_model, tiers.fast_model):
        if m not in pricing:
            raise ConfigError("UNKNOWN_MODEL_PRICING", f"no pricing configured for tier model {m!r} (fail-closed)")
    limits = BudgetLimits.model_validate_json(run_row["budget_limits_json"])
    gov = BudgetGovernor(db, BillingLedger(ws / ART / LEDGER_NAME), run_row["run_id"], limits, pricing,
                         wall_clock_base_s=float(run_row["wall_clock_used_s"] or 0.0))
    fsm_ref: dict[str, Any] = {}

    def diag(kind: str, payload: dict[str, Any]) -> None:
        if "fsm" in fsm_ref:
            fsm_ref["fsm"].diagnostic(kind, payload)

    agent = OuterLLMAgent(tiers, gov, diagnostics=diag)
    falsum = FalsumSeam(ws / ART / "falsum", budget_hook=gov, provider=tiers.provider, api_key=tiers.api_key,
                        tier_overrides={"reasoning": tiers.reasoning_model, "fast": tiers.fast_model})
    task = TaskSpec.model_validate_json(run_row["task_spec_json"])
    target = Path(args.cargo_target_dir).resolve() if getattr(args, "cargo_target_dir", None) else None
    fsm = ArtifaxFSM(ws, db=db, governor=gov, task=task, run_id=run_row["run_id"], agent=agent, falsum=falsum,
                     reporter=DocsReporter(ws, db, run_row["run_id"]), cargo_target_dir=target)
    fsm_ref["fsm"] = fsm
    return fsm, agent, gov


def _finish(fsm: Any, verdict: str) -> int:
    code = int(TERMINAL_VERDICT_EXIT.get(verdict, ExitCode.EXIT_STALLED_CIRCUIT_BREAKER))
    rem = fsm.gov.remaining(cycles_used=fsm.cycle_id)
    _out({"run_id": fsm.run_id, "verdict": verdict, "exit_code": code, "cycles": fsm.cycle_id,
          "reason": fsm.ctx.get("terminal_reason", ""), "remaining_usd": round(rem.cost_usd, 6),
          "dossier": "DESIGN_DOSSIER.md", "progress_log": "PROGRESS_LOG.md"})
    return code


def cmd_run(args: argparse.Namespace) -> int:
    from .control.llm_agent import OuterLLMAgent, resolve_tier_config
    from .governance.budget_governor import BudgetGovernor
    from .schemas.llm_io import TaskSpecDraft
    from .schemas.task_spec import TaskSpec
    from .storage.billing_ledger import BillingLedger
    from .storage.state_db import utc_now

    ws = _ws(args)
    art = ws / ART
    if (art / DB_NAME).is_file():
        raise ConfigError("WORKSPACE_HAS_RUN", "this workspace already holds a run; use `artifax resume`")
    if sum(x is not None for x in (args.goal, args.goal_file, args.task_spec)) != 1:
        raise ConfigError("GOAL_REQUIRED", "give exactly one of --goal, --goal-file or --task-spec")
    pricing = _load_pricing(args.pricing)
    limits = _limits(args)
    profile_map = {"standard": "STANDARD", "shbt": "SHBT_EXTENDED", "auto-frontier": "AUTO_FRONTIER"}
    profile = profile_map[getattr(args, "physics_profile", "standard")]
    epistemic_scope = "STANDARD_PHYSICS"
    shbt_pack_digest: str | None = None
    if profile == "SHBT_EXTENDED":
        from .extensions.shbt.loader import verify_shbt_pack_seal
        epistemic_scope = "CONDITIONAL_SHBT_MODEL"
        shbt_pack_digest = verify_shbt_pack_seal().pack_blake3
    art.mkdir(parents=True, exist_ok=True)
    with _RunLock(art):
        db = _open_db(ws, read_only=False)
        run_id = "run_" + uuid.uuid4().hex[:16]
        if args.task_spec:
            raw = json.loads(Path(args.task_spec).read_text(encoding="utf-8"))
            if "task_lock_blake3" in raw:
                from .composition.system_ir import verify_task_lock
                task = TaskSpec.model_validate(raw)
                if not verify_task_lock(task):
                    raise IntegrityError("TASK_LOCK_SEAL_MISMATCH", "the supplied TaskSpec seal does not verify")
            else:
                task = draft_to_task_spec(TaskSpecDraft.model_validate(raw), raw.get("raw_goal_text", "") or
                                          json.dumps(raw, sort_keys=True), physics_profile=profile,
                                          epistemic_scope=epistemic_scope, shbt_pack_blake3=shbt_pack_digest)
        else:
            goal = args.goal if args.goal is not None else Path(args.goal_file).read_text(encoding="utf-8")
            tiers = resolve_tier_config(provider=args.provider, reasoning_model=args.reasoning_model,
                                        fast_model=args.fast_model)
            gov0 = BudgetGovernor(db, BillingLedger(art / LEDGER_NAME), run_id, limits, pricing)
            init_agent = OuterLLMAgent(tiers, gov0, diagnostics=lambda k, pl: _init_diag(ws, db, run_id, k, pl))
            _err("INIT_LOCK: two-stage reasoning -> translation of the goal into a locked TaskSpec")
            with db.begin_immediate() as cur:  # provisional row so cycle-0 reservations belong to this run
                cur.execute("INSERT INTO runs (run_id, task_lock_digest, task_spec_json, budget_limits_json, fsm_state,"
                            " started_at_utc, updated_at_utc) VALUES (?,?,?,?,?,?,?)",
                            (run_id, "0" * 64, "{}", limits.model_dump_json(), "INIT_LOCK", utc_now(), utc_now()))
            def _validate_draft(d: Any) -> str | None:
                try:
                    draft_to_task_spec(d, goal, physics_profile=profile, epistemic_scope=epistemic_scope,
                                       shbt_pack_blake3=shbt_pack_digest)
                except ConfigError as exc:
                    return f"{exc.code}: {exc.message}"
                except ValueError as exc:
                    return str(exc)[:300]
                return None

            draft = init_agent.init_lock(
                goal,
                {"instructions": "ids lowercase snake_case; SI or derived unit labels like 'm', 'm^2', 'K', 'W', 'W/(m^2*K)', '1'"},
                validate=_validate_draft,
            )
            task = draft_to_task_spec(draft, goal, physics_profile=profile, epistemic_scope=epistemic_scope,
                                      shbt_pack_blake3=shbt_pack_digest)
        with db.begin_immediate() as cur:
            cur.execute("INSERT INTO runs (run_id, task_lock_digest, task_spec_json, budget_limits_json, fsm_state, "
                        "started_at_utc, updated_at_utc) VALUES (?,?,?,?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET "
                        "task_lock_digest=excluded.task_lock_digest, task_spec_json=excluded.task_spec_json, "
                        "fsm_state=excluded.fsm_state",
                        (run_id, task.task_lock_blake3, task.model_dump_json(), limits.model_dump_json(), "INIT",
                         utc_now(), utc_now()))
        _err(f"TaskSpec {task.task_id} locked (0x10 {task.task_lock_blake3[:16]}); run {run_id}")
        row = _latest_run(db)
        fsm, _, _ = _assemble(ws, db, row, args, pricing)
        verdict = fsm.run()
        return _finish(fsm, verdict)


def _init_diag(ws: Path, db: Any, run_id: str, kind: str, payload: dict[str, Any]) -> None:
    """Persist cycle-0 (INIT_LOCK) diagnostics, including the Call-1 reasoning artifact, for audit."""
    with db.begin_immediate() as cur:
        seq = cur.execute("SELECT COALESCE(MAX(seq), -1) + 1 FROM diagnostics WHERE run_id=? AND cycle_id=0",
                          (run_id,)).fetchone()[0]
        cur.execute("INSERT INTO diagnostics (run_id, cycle_id, seq, kind, payload_json) VALUES (?,?,?,?,?)",
                    (run_id, 0, seq, kind, json.dumps(payload, sort_keys=True, default=str)))
    if kind == "REASONING_ARTIFACT":
        d = ws / ART / "cycles" / "0000"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"reasoning_{seq:02d}_init_lock.md").write_text(str(payload.get("text", "")), encoding="utf-8")


def _verify_resume_integrity(ws: Path, db: Any, row: Any) -> None:
    from .docs_writer.reporter import DOSSIER, MANIFEST
    from .storage.billing_ledger import BillingLedger
    from .storage.run_manifest import file_digest, read_manifest, verify_manifest_seal

    ok, why = BillingLedger(ws / ART / LEDGER_NAME).verify_chain()
    if not ok:
        raise IntegrityError("BILLING_LEDGER_CHAIN_BROKEN", why)
    man = read_manifest(ws / ART / MANIFEST)
    if man is None:
        return  # crashed before the first cycle completed
    if not verify_manifest_seal(man):
        raise IntegrityError("RUN_MANIFEST_SEAL_MISMATCH", "run_manifest.json was edited out of band")
    if man.get("task_lock_digest") != row["task_lock_digest"]:
        raise IntegrityError("RUN_MANIFEST_TASK_MISMATCH", "the manifest binds a different TaskSpec lock")
    if man.get("dossier_digest") and man["dossier_digest"] != file_digest(ws / DOSSIER):
        raise IntegrityError("DOSSIER_EDITED_OUT_OF_BAND", "DESIGN_DOSSIER.md differs from its sealed digest")


def _merge_resume_limits(existing_json: str, args: argparse.Namespace) -> tuple[BudgetLimits, bool]:
    base = BudgetLimits.model_validate_json(existing_json).model_dump()
    changed = False
    for flag, field_name in (("max_cost_usd", "max_cost_usd"), ("max_cycles", "max_cycles"),
                             ("max_wall_clock_s", "max_wall_clock_s"), ("max_input_tokens", "max_total_input_tokens"),
                             ("max_output_tokens", "max_total_output_tokens"),
                             ("max_tokens_per_cycle", "max_tokens_per_cycle")):
        v = getattr(args, flag, None)
        if v is not None:
            base[field_name] = v
            changed = True
    try:
        return BudgetLimits(**base), changed
    except ValueError as exc:
        raise ConfigError("BUDGET_LIMITS_INVALID", str(exc)[:200]) from exc


def cmd_resume(args: argparse.Namespace) -> int:
    from .storage.state_db import utc_now

    ws = _ws(args)
    art = ws / ART
    pricing = _load_pricing(args.pricing)
    if not art.is_dir():
        raise ConfigError("NO_RUN_IN_WORKSPACE", "no .artifax directory in this workspace")
    with _RunLock(art):
        db = _open_db(ws, read_only=False)
        row = _latest_run(db)
        _verify_resume_integrity(ws, db, row)
        merged_limits, limits_changed = _merge_resume_limits(row["budget_limits_json"], args)
        reopen_checkpoint = row["fsm_state"] == "BUDGET_EXHAUSTED_CHECKPOINTED"
        if limits_changed or reopen_checkpoint:
            ctx = json.loads(row["fsm_context_json"] or "{}")
            next_state = row["fsm_state"]
            term = row["terminal_verdict"]
            if reopen_checkpoint:
                next_state = "INIT" if int(row["current_cycle"] or 0) == 0 else "DIAGNOSE_SIM_BOTTLENECK"
                term = None
                ctx.pop("pending_verdict", None)
                ctx["terminal_reason"] = ""
            with db.begin_immediate() as cur:
                cur.execute(
                    "UPDATE runs SET budget_limits_json=?, fsm_state=?, fsm_context_json=?, "
                    "terminal_verdict=?, updated_at_utc=? WHERE run_id=?",
                    (merged_limits.model_dump_json(), next_state, json.dumps(ctx, sort_keys=True, default=str),
                     term, utc_now(), row["run_id"]),
                )
            row = _latest_run(db)
        fsm, _, gov = _assemble(ws, db, row, args, pricing)
        promoted = gov.recover_orphaned_reservations()
        if promoted:
            _err(f"recovered {promoted} orphaned reservation(s) as CRASH_CHARGED")
        _err(f"resuming {row['run_id']} from {row['fsm_state']} at cycle {row['current_cycle']}")
        verdict = fsm.run()
        return _finish(fsm, verdict)


# ----------------------------------------------------------------------------------------- read-only commands
def cmd_status(args: argparse.Namespace) -> int:
    ws = _ws(args)
    db = _open_db(ws, read_only=True)
    row = _latest_run(db)
    ctx = json.loads(row["fsm_context_json"] or "{}")
    spend = db.query_one(
        "SELECT COALESCE(SUM(CASE WHEN status IN ('PENDING','CRASH_CHARGED') THEN reserved_cost_usd ELSE actual_cost_usd "
        "END),0) AS usd, COUNT(*) AS n FROM budget_reservations WHERE run_id=? AND status != 'CANCELLED'",
        (row["run_id"],))
    limits = json.loads(row["budget_limits_json"] or "{}")
    cycles = [dict(r) for r in db.query("SELECT cycle_id, phase, falsum_verdict, outcome, hypervolume, cost_usd "
                                        "FROM cycles WHERE run_id=? ORDER BY cycle_id", (row["run_id"],))]
    _out({"run_id": row["run_id"], "fsm_state": row["fsm_state"], "cycle": row["current_cycle"],
          "terminal_verdict": row["terminal_verdict"], "task_lock_digest": row["task_lock_digest"],
          "active_model_digest": row["active_model_digest"], "spend_usd": round(float(spend["usd"]), 6),
          "reservations": int(spend["n"]), "max_cost_usd": limits.get("max_cost_usd"),
          "certified_bounds": ctx.get("certified_bounds") or {}, "cycles": cycles})
    db.close()
    return 0


def _active_ir(db: Any, row: Any):
    from .composition.tx_store import TxStore
    ir = TxStore(db, row["run_id"]).active()
    if ir is None:
        raise ConfigError("NO_ACTIVE_MODEL", "no certified SystemModelIR has been committed yet")
    return ir


def cmd_simulate(args: argparse.Namespace) -> int:
    from .sim.cargo_driver import build_simulator, run_simulator
    ws = _ws(args)
    db = _open_db(ws, read_only=True)
    ir = _active_ir(db, _latest_run(db))
    db.close()
    point = {d.name: 0.5 * (d.lo + d.hi) for d in ir.design_variables}
    for raw_kv in args.point or ():
        for kv in (item.strip() for item in raw_kv.split(",") if item.strip()):
            k, _, v = kv.partition("=")
            if k not in point:
                raise ConfigError("UNKNOWN_DESIGN_VARIABLE", k)
            try:
                point[k] = float(v)
            except ValueError as exc:
                raise ConfigError("BAD_POINT_VALUE", kv) from exc
    target = Path(args.cargo_target_dir).resolve() if args.cargo_target_dir else None
    binary = build_simulator(ir, ws / ART / "sim_workspace" / "cli", target_dir=target).binary
    if args.optimize:
        res = run_simulator(binary, {"cmd": "optimize", "seed": args.seed, "population": 32, "generations": 25})
    else:
        res = run_simulator(binary, {"cmd": "probe", "points": [point]})
    _out({"model_blake3": ir.model_blake3, "request": "optimize" if args.optimize else "probe", "result": res})
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    from .sim.cpp20_exporter import emit_cpp20
    from .sim.py_oracle import emit_oracle
    from .sim.rust_emitter import emit_crate, runtime_crate_dir
    ws = _ws(args)
    db = _open_db(ws, read_only=True)
    ir = _active_ir(db, _latest_run(db))
    db.close()
    out = Path(args.out).resolve()
    if out.exists() and any(out.iterdir()):
        raise ConfigError("EXPORT_DIR_NOT_EMPTY", out.name)
    if args.lang == "rust":
        files = emit_crate(ir, vendored=True)
        rt = runtime_crate_dir()
        files["runtime/Cargo.toml"] = (rt / "Cargo.toml").read_text(encoding="utf-8")
        for f in sorted((rt / "src").glob("*.rs")):
            files[f"runtime/src/{f.name}"] = f.read_text(encoding="utf-8")
    elif args.lang == "python":
        files = emit_oracle(ir)
    else:
        files = emit_cpp20(ir)
    for rel, text in sorted(files.items()):
        p = out / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")
    _out({"model_blake3": ir.model_blake3, "lang": args.lang, "files": sorted(files)})
    return 0


def audit_workspace(ws: Path) -> dict[str, Any]:
    """Recompute every seal and hash chain in the workspace; zero network, zero LLM."""
    from .composition.system_ir import verify_system_ir_seal, verify_task_lock
    from .composition.tx_store import TxStore
    from .composition.vault_admission import verify_bundle_integrity
    from .consistency.infeasibility import InfeasibilityCertificate, verify_certificate
    from .consistency.pipeline import verify_audit_seal
    from .docs_writer.reporter import DOSSIER, MANIFEST
    from .governance.budget_governor import ledger_spend
    from .governance.refutation_ledger import RefutationLedger
    from .schemas.consistency import ConsistencyAuditReport
    from .schemas.task_spec import TaskSpec
    from .storage.billing_ledger import BillingLedger
    from .storage.run_manifest import file_digest, read_manifest, verify_manifest_seal

    db = _open_db(ws, read_only=True)
    row = _latest_run(db)
    rid = row["run_id"]
    checks: dict[str, Any] = {}
    try:
        task = TaskSpec.model_validate_json(row["task_spec_json"])
        checks["task_lock_0x10"] = verify_task_lock(task) and task.task_lock_blake3 == row["task_lock_digest"]
    except ValueError:
        checks["task_lock_0x10"] = False
    store = TxStore(db, rid)
    snaps = store.history()
    checks["model_snapshots_0x11"] = all(verify_system_ir_seal(store.load(d)) for d in snaps)
    audits = [ConsistencyAuditReport.model_validate_json(r["payload_json"]) for r in
              db.query("SELECT payload_json FROM diagnostics WHERE run_id=? AND kind='CONSISTENCY_AUDIT'", (rid,))]
    checks["consistency_audits_0x14"] = all(verify_audit_seal(a) for a in audits)
    checks["refutation_ledger_0x15"] = RefutationLedger(db, rid).verify()
    certs = db.query("SELECT certificate_blake3, payload_json FROM terminal_certificates WHERE run_id=?", (rid,))
    cert_ok = True
    for c in certs:
        p = json.loads(c["payload_json"])
        p.pop("schema_version", None)
        cert_ok &= verify_certificate(InfeasibilityCertificate(**{**p, "mus": tuple(p["mus"]),
                                                                  "mus_expressions": tuple(p["mus_expressions"])},
                                                               certificate_blake3=c["certificate_blake3"]))
    checks["infeasibility_certificates_0x17"] = cert_ok
    ledger = BillingLedger(ws / ART / LEDGER_NAME)
    chain_ok, why = ledger.verify_chain()
    checks["billing_ledger_chain"] = chain_ok
    sql_usd = float(db.query_one(
        "SELECT COALESCE(SUM(CASE WHEN status IN ('PENDING','CRASH_CHARGED') THEN reserved_cost_usd ELSE actual_cost_usd "
        "END),0) AS u FROM budget_reservations WHERE status != 'CANCELLED'")["u"])
    led = ledger_spend(ws / ART / LEDGER_NAME)
    checks["billing_ledger_matches_sqlite"] = abs(led["usd"] - sql_usd) <= 1e-9 + 1e-9 * abs(sql_usd)
    man = read_manifest(ws / ART / MANIFEST)
    checks["run_manifest_0x16"] = man is not None and verify_manifest_seal(man) \
        and man.get("task_lock_digest") == row["task_lock_digest"] \
        and man.get("dossier_digest") == file_digest(ws / DOSSIER) \
        and man.get("active_model_digest") == row["active_model_digest"]
    vault_runs = sorted(set((man or {}).get("vault_run_ids") or ()) |
                        set(json.loads(row["fsm_context_json"] or "{}").get("vault_runs") or ()))
    vault_ok, vault_err = True, ""
    for vr in vault_runs:
        try:
            verify_bundle_integrity(ws / ART / "falsum", vr)
        except ArtifaxError as exc:
            vault_ok, vault_err = False, f"{vr}: {exc.code}"
            break
    checks["vault_bundles_blake3"] = vault_ok
    used_shbt_digest = (man or {}).get("shbt_pack_blake3") or (
        task.shbt_pack_blake3 if checks["task_lock_0x10"] else None
    )
    if used_shbt_digest or (man or {}).get("epistemic_scope") == "CONDITIONAL_SHBT_MODEL":
        from .extensions.shbt.loader import verify_shbt_pack_seal
        try:
            shbt_man = verify_shbt_pack_seal()
            checks["shbt_pack_0x18"] = bool(used_shbt_digest) and shbt_man.pack_blake3 == used_shbt_digest
        except ArtifaxError:
            checks["shbt_pack_0x18"] = False
    db.close()
    return {"run_id": rid, "verdict": row["terminal_verdict"], "passed": all(bool(v) for v in checks.values()),
            "checks": checks, "vault_runs": len(vault_runs), "snapshots": len(snaps), "consistency_audits": len(audits),
            "ledger_spend_usd": round(led["usd"], 6), "sqlite_spend_usd": round(sql_usd, 6),
            "detail": {"ledger": why if not chain_ok else "", "vault": vault_err}}


def cmd_audit(args: argparse.Namespace) -> int:
    rep = audit_workspace(_ws(args))
    _out(rep)
    return 0 if rep["passed"] else int(ExitCode.EXIT_INTEGRITY_OR_TAMPER_ERROR)


# ---------------------------------------------------------------------------------------------------- parser
class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # argparse would exit 2, which is reserved for infeasibility
        self.print_usage(sys.stderr)
        _err(f"usage error: {message}")
        raise SystemExit(int(ExitCode.EXIT_CLI_OR_CONFIG_ERROR))


def _llm_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--provider", help="LLM provider (else ARTIFAX_LLM_PROVIDER / HYPO_LLM_PROVIDER)")
    p.add_argument("--reasoning-model", help="Call-1 reasoning tier model (else ARTIFAX_LLM_TIER_REASONING)")
    p.add_argument("--fast-model", help="Call-2 translation tier model (else ARTIFAX_LLM_TIER_FAST)")
    p.add_argument("--pricing", help="JSON pricing file {model_id: {input_usd_per_1m, output_usd_per_1m}} "
                                     "(else ARTIFAX_PRICING_FILE); unknown models fail closed")
    p.add_argument("--cargo-target-dir", help="shared CARGO_TARGET_DIR for simulator builds")


def _budget_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--max-cost-usd", type=float)
    p.add_argument("--max-cycles", type=int)
    p.add_argument("--max-wall-clock-s", type=float)
    p.add_argument("--max-input-tokens", type=int)
    p.add_argument("--max-output-tokens", type=int)
    p.add_argument("--max-tokens-per-cycle", type=int)


def build_parser() -> argparse.ArgumentParser:
    ap = _Parser(prog="artifax", description="Closed-loop, budget-governed engineering design agent")
    sub = ap.add_subparsers(dest="command", required=True, parser_class=_Parser)

    def ws_flag(p: argparse.ArgumentParser) -> None:
        p.add_argument("--workspace", "-w", default=".", help="workspace directory (default: current directory)")

    r = sub.add_parser("run", help="lock a goal and run the closed loop to an absorbing verdict")
    ws_flag(r)
    g = r.add_argument_group("goal (exactly one)")
    g.add_argument("--goal", help="design goal prose")
    g.add_argument("--goal-file", help="file holding the design goal prose")
    g.add_argument("--task-spec", help="TaskSpecDraft or sealed TaskSpec JSON (skips the INIT_LOCK LLM step)")
    _llm_flags(r)
    r.add_argument("--physics-profile", choices=("standard", "shbt", "auto-frontier"), default="standard",
                   help="physics profile: standard (default, zero SHBT), shbt (opt-in sealed shbt_pack.v1), "
                        "or auto-frontier (standard first, escalates to SHBT only on certified 0x17 infeasibility)")
    _budget_flags(r)
    r.set_defaults(func=cmd_run)

    rs = sub.add_parser("resume", help="resume the workspace's run from its last committed state")
    ws_flag(rs)
    _llm_flags(rs)
    _budget_flags(rs)
    rs.set_defaults(func=cmd_resume)

    st = sub.add_parser("status", help="read-only JSON status (safe while a run is active)")
    ws_flag(st)
    st.add_argument("--json", action="store_true", help="emit machine-readable JSON (always enabled)")
    st.set_defaults(func=cmd_status)

    sm = sub.add_parser("simulate", help="probe or optimize the active certified simulator")
    ws_flag(sm)
    sm.add_argument("--point", "--params", dest="point", action="append", metavar="NAME=VALUE",
                    help="design variable value (repeatable or comma-separated)")
    sm.add_argument("--optimize", action="store_true", help="run the multi-objective optimizer instead of a probe")
    sm.add_argument("--seed", type=int, default=20260101)
    sm.add_argument("--cargo-target-dir")
    sm.set_defaults(func=cmd_simulate)

    ex = sub.add_parser("export-sim", help="export the active simulator as standalone source")
    ws_flag(ex)
    ex.add_argument("--lang", choices=("rust", "python", "cpp20"), required=True)
    ex.add_argument("--out", required=True, help="empty output directory")
    ex.set_defaults(func=cmd_export)

    au = sub.add_parser("audit", help="recompute every seal, hash chain and Vault bundle digest")
    ws_flag(au)
    au.set_defaults(func=cmd_audit)
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    from .control.llm_agent import TranslationFailed
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except ArtifaxError as exc:
        _err(f"{type(exc).__name__} {exc.code}: {exc.message}")
        return int(exc.exit_code)
    except BudgetExceededAbort as exc:  # only reachable before the FSM exists (INIT_LOCK); the FSM checkpoints itself
        _err(f"budget cap reached on axis {exc.axis} before the TaskSpec was locked")
        return int(ExitCode.EXIT_BUDGET_EXHAUSTED)
    except TranslationFailed as exc:
        _err(f"translation failed at {exc.step}: {exc.error[:300]}")
        return int(ExitCode.EXIT_STALLED_CIRCUIT_BREAKER)
    except (OSError, ValueError) as exc:
        _err(f"configuration error: {type(exc).__name__}: {str(exc)[:300]}")
        return int(ExitCode.EXIT_CLI_OR_CONFIG_ERROR)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

