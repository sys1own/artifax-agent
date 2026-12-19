"""Headless run/resume lifecycle orchestration (Layer 5, zero stdout, zero sys.exit)."""
from __future__ import annotations

import json
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from ..schemas.budget import BudgetLimits, ModelPricingRate
from ..schemas.errors import TERMINAL_VERDICT_EXIT, ConfigError, ExitCode, IntegrityError
from . import ART, DB_NAME, LEDGER_NAME
from ..control.capability_preflight import blocking_findings, ranked_hints
from .assemble import assemble_fsm
from .lock import check_numeric_fidelity, draft_to_task_spec, placeholder_constants
from .lock_domain import check_domain_wellposedness, domain_diagnostic, rename_reserved_symbols, repair_auxiliary_bounds
from .locking import RunLock
from .readonly import latest_run, open_db

__all__ = [
    "RunOutcome",
    "init_diag",
    "verify_resume_integrity",
    "merge_limits",
    "start_run",
    "resume_run",
    "PROFILE_MAP",
]

PROFILE_MAP = {"standard": "STANDARD", "shbt": "SHBT_EXTENDED", "auto-frontier": "AUTO_FRONTIER"}


@dataclass(frozen=True)
class RunOutcome:
    run_id: str
    verdict: str
    exit_code: int
    cycles: int
    reason: str
    remaining_usd: float
    paused: bool = False


def init_diag(ws: Path, db: Any, run_id: str, kind: str, payload: dict[str, Any]) -> None:
    """Persist cycle-0 (INIT_LOCK) diagnostics, including Call-1 reasoning artifacts, for audit."""
    with db.begin_immediate() as cur:
        seq = cur.execute(
            "SELECT COALESCE(MAX(seq), -1) + 1 FROM diagnostics WHERE run_id=? AND cycle_id=0", (run_id,)
        ).fetchone()[0]
        cur.execute(
            "INSERT INTO diagnostics (run_id, cycle_id, seq, kind, payload_json) VALUES (?,?,?,?,?)",
            (run_id, 0, seq, kind, json.dumps(payload, sort_keys=True, default=str)),
        )
    if kind == "REASONING_ARTIFACT":
        d = Path(ws) / ART / "cycles" / "0000"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"reasoning_{seq:02d}_init_lock.md").write_text(str(payload.get("text", "")), encoding="utf-8")


def verify_resume_integrity(ws: Path, db: Any, row: Any) -> None:
    """Verify billing ledger chain, manifest seal, task lock binding, and dossier digest before resume."""
    from ..docs_writer.reporter import DOSSIER, MANIFEST
    from ..storage.billing_ledger import BillingLedger
    from ..storage.run_manifest import file_digest, read_manifest, verify_manifest_seal

    ws = Path(ws)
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


def merge_limits(existing_json: str, overrides: Mapping[str, Any]) -> tuple[BudgetLimits, bool]:
    """Merge non-None budget overrides onto an existing BudgetLimits JSON payload."""
    base = BudgetLimits.model_validate_json(existing_json).model_dump()
    changed = False
    mapping = (
        ("max_cost_usd", "max_cost_usd"),
        ("max_cycles", "max_cycles"),
        ("max_wall_clock_s", "max_wall_clock_s"),
        ("max_input_tokens", "max_total_input_tokens"),
        ("max_total_input_tokens", "max_total_input_tokens"),
        ("max_output_tokens", "max_total_output_tokens"),
        ("max_total_output_tokens", "max_total_output_tokens"),
        ("max_tokens_per_cycle", "max_tokens_per_cycle"),
    )
    for src_key, field_name in mapping:
        v = overrides.get(src_key)
        if v is not None:
            base[field_name] = v
            changed = True
    try:
        return BudgetLimits(**base), changed
    except ValueError as exc:
        raise ConfigError("BUDGET_LIMITS_INVALID", str(exc)[:200]) from exc


def _resolve_profile(physics_profile: str) -> tuple[str, str, str | None]:
    profile = PROFILE_MAP.get(physics_profile, physics_profile)
    if profile not in ("STANDARD", "SHBT_EXTENDED", "AUTO_FRONTIER"):
        raise ConfigError("INVALID_PHYSICS_PROFILE", physics_profile)
    epistemic_scope = "STANDARD_PHYSICS"
    shbt_pack_digest: str | None = None
    if profile == "SHBT_EXTENDED":
        from ..extensions.shbt.loader import verify_shbt_pack_seal

        epistemic_scope = "CONDITIONAL_SHBT_MODEL"
        shbt_pack_digest = verify_shbt_pack_seal().pack_blake3
    return profile, epistemic_scope, shbt_pack_digest


def _emit_web_event(ws: Path, kind: str, payload: Mapping[str, Any]) -> None:
    from ..storage.state_db import utc_now

    art = Path(ws) / ART
    art.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"ts": utc_now(), "kind": kind, **payload}, sort_keys=True, default=str)
    with open(art / "events.jsonl", "a", encoding="utf-8", newline="\n") as fh:
        fh.write(line + "\n")
        fh.flush()


def _build_outcome(fsm: Any, verdict: str) -> RunOutcome:
    from ..control.fsm import TERMINAL_STATES

    paused = verdict not in TERMINAL_STATES
    code = 0 if paused else int(TERMINAL_VERDICT_EXIT.get(verdict, ExitCode.EXIT_STALLED_CIRCUIT_BREAKER))
    rem = fsm.gov.remaining(cycles_used=fsm.cycle_id)
    return RunOutcome(
        run_id=fsm.run_id,
        verdict=verdict,
        exit_code=code,
        cycles=fsm.cycle_id,
        reason=str(fsm.ctx.get("terminal_reason", "")),
        remaining_usd=round(rem.cost_usd, 6),
        paused=paused,
    )


def _post_run_tech_spec(ws: Path, db: Any, opts: Any, log: Callable[[str], None]) -> None:
    """Layer-5 post-run hook (after `fsm.run()` returned a terminal verdict): never raises, never alters the outcome."""
    if opts is None or not getattr(opts, "enabled", False):
        return
    try:
        from .tech_spec_service import run_post_run_tech_spec

        run_post_run_tech_spec(ws, db, latest_run(db), opts, log=log)
    except Exception:  # noqa: BLE001 - strictly non-blocking
        pass


def _recover_post_run_reservations(fsm: Any, log: Callable[[str], None]) -> None:
    recover = getattr(getattr(fsm, "gov", None), "recover_orphaned_reservations", None)
    if callable(recover):
        promoted = recover()
        if promoted:
            log(f"recovered {promoted} post-run reservation(s) as CRASH_CHARGED")


def _revise_lock(ws: Path, db: Any, run_id: str, agent: Any, goal: str, parent_spec: Mapping[str, Any],
                 profile: str, epistemic_scope: str, shbt_pack_digest: Any) -> Any:
    """P0-3: Linked Revision lock = parent's sealed TaskSpec + a structured delta (never a re-translation)."""
    from ..schemas.llm_io import TaskSpecDelta
    from ..schemas.task_spec import TaskSpec
    from .lineage import _HEADER_RE
    from .revision import apply_delta, changes_vs_parent, task_to_draft

    parent = task_to_draft(TaskSpec.model_validate(dict(parent_spec)))
    directive = _HEADER_RE.sub("", goal).strip() or goal

    def _check(delta: TaskSpecDelta) -> str | None:
        try:
            child = apply_delta(parent, delta, directive)
            draft_to_task_spec(child, directive, physics_profile=profile, epistemic_scope=epistemic_scope,
                               shbt_pack_blake3=shbt_pack_digest)
        except ConfigError as exc:
            return f"{exc.code}: {exc.message}"
        except ValueError as exc:
            return str(exc)[:300]
        lost = check_numeric_fidelity(child, directive)
        if lost:
            return ("LOCK_NUMERIC_FIDELITY: these numbers from the directive are missing or changed: "
                    + "; ".join(lost) + ". Copy every number of the directive exactly.")
        return None

    delta = agent.revise_lock(parent.model_dump_json(), directive,
                              {"instructions": "ids as in the parent; SI unit labels like 'm', 'K', 'W', 'Pa', '1'",
                               "parent_ids": {"constants": [c.name for c in parent.global_constants],
                                              "design_variables": [d.name for d in parent.design_variables],
                                              "objectives": [o.objective_id for o in parent.objectives],
                                              "constraints": [c.constraint_id for c in parent.constraints]}},
                              validate=_check)
    child = apply_delta(parent, delta, directive)
    changes = changes_vs_parent(parent, child)
    web = ws / ART / "web"
    web.mkdir(parents=True, exist_ok=True)
    (web / "changes_vs_parent.json").write_text(json.dumps({"changes": changes}, indent=1, sort_keys=True),
                                                encoding="utf-8")
    init_diag(ws, db, run_id, "REVISION_DELTA", {"n_changes": len(changes), "changes": changes[:20]})
    return child


def start_run(
    ws: Path,
    *,
    goal: str | None = None,
    task_spec_raw: Mapping[str, Any] | None = None,
    physics_profile: str = "standard",
    limits: BudgetLimits,
    pricing: Mapping[str, ModelPricingRate],
    provider: str | None = None,
    reasoning_model: str | None = None,
    fast_model: str | None = None,
    cargo_target_dir: str | Path | None = None,
    cancel_check: Callable[[], str | None] | None = None,
    inherited: Any = None,
    assembler: Callable[..., tuple[Any, Any, Any]] = assemble_fsm,
    emit_web_phases: bool = False,
    log: Callable[[str], None] | None = None,
    tech_spec: Any = None,
) -> RunOutcome:
    """Start a new run or re-enter a provisional INIT_LOCK row (G3).

    `tech_spec` (a `TechSpecOptions`, default None = off) enables the strictly non-blocking post-run TECH_SPEC.md step."""
    from ..control.fsm import TERMINAL_STATES
    from ..control.llm_agent import OuterLLMAgent, resolve_tier_config
    from ..docs_writer.reporter import refresh_documents
    from ..governance.budget_governor import BudgetGovernor
    from ..schemas.llm_io import TaskSpecDraft
    from ..schemas.task_spec import TaskSpec
    from ..storage.billing_ledger import BillingLedger
    from ..storage.state_db import utc_now

    ws = Path(ws).resolve()
    art = ws / ART
    _log = log or (lambda msg: print(f"[artifax] {msg}", file=sys.stderr))
    profile, epistemic_scope, shbt_pack_digest = _resolve_profile(physics_profile)

    existing_provisional_run_id: str | None = None
    if (art / DB_NAME).is_file():
        db_check = open_db(ws, read_only=True)
        try:
            prow = db_check.query_one("SELECT run_id, task_lock_digest, task_spec_json FROM runs ORDER BY rowid DESC LIMIT 1")
            if prow is not None and prow["task_lock_digest"] == "0" * 64 and prow["task_spec_json"] == "{}":
                existing_provisional_run_id = str(prow["run_id"])
            else:
                raise ConfigError("WORKSPACE_HAS_RUN", "this workspace already holds a run; use `artifax resume`")
        finally:
            db_check.close()

    art.mkdir(parents=True, exist_ok=True)
    with RunLock(art):
        db = open_db(ws, read_only=False)
        try:
            run_id = existing_provisional_run_id or ("run_" + uuid.uuid4().hex[:16])
            if task_spec_raw is not None:
                raw = dict(task_spec_raw)
                if "task_lock_blake3" in raw:
                    from ..composition.system_ir import verify_task_lock

                    task = TaskSpec.model_validate(raw)
                    if not verify_task_lock(task):
                        raise IntegrityError("TASK_LOCK_SEAL_MISMATCH", "the supplied TaskSpec seal does not verify")
                else:
                    raw_goal = str(raw.pop("raw_goal_text", "") or "")
                    task = draft_to_task_spec(
                        TaskSpecDraft.model_validate(raw),
                        raw_goal or json.dumps(raw, sort_keys=True),
                        physics_profile=profile,
                        epistemic_scope=epistemic_scope,
                        shbt_pack_blake3=shbt_pack_digest,
                    )
            else:
                if not goal or not goal.strip():
                    raise ConfigError("GOAL_REQUIRED", "a design directive or TaskSpec is required")
                if emit_web_phases:
                    _emit_web_event(ws, "WEB_PHASE", {"phase": "init_lock_start", "run_id": run_id})
                tiers = resolve_tier_config(
                    provider=provider, reasoning_model=reasoning_model, fast_model=fast_model
                )
                gov0 = BudgetGovernor(db, BillingLedger(art / LEDGER_NAME), run_id, limits, pricing)
                def _init_diagnostic(kind: str, payload: dict[str, Any]) -> None:
                    init_diag(ws, db, run_id, kind, payload)
                    if emit_web_phases and kind in ("INIT_LOCK_TRANSLATION_RETRY", "INIT_LOCK_REDRAFT"):
                        _emit_web_event(ws, kind, {"run_id": run_id, "cycle": 0, "attempt": payload.get("attempt")})

                agent_kw: dict[str, Any] = {"diagnostics": _init_diagnostic}
                if cancel_check is not None:
                    agent_kw["cancel_check"] = cancel_check
                init_agent = OuterLLMAgent(tiers, gov0, **agent_kw)
                _log("INIT_LOCK: two-stage reasoning -> translation of the goal into a locked TaskSpec")
                if existing_provisional_run_id is None:
                    with db.begin_immediate() as cur:
                        cur.execute(
                            "INSERT INTO runs (run_id, task_lock_digest, task_spec_json, budget_limits_json, fsm_state,"
                            " started_at_utc, updated_at_utc) VALUES (?,?,?,?,?,?,?)",
                            (run_id, "0" * 64, "{}", limits.model_dump_json(), "INIT_LOCK", utc_now(), utc_now()),
                        )
                else:
                    gov0.recover_orphaned_reservations()

                domain_state = {"flagged": False}

                def _validate_draft(d: Any) -> str | None:
                    try:
                        draft_to_task_spec(
                            d,
                            goal,
                            physics_profile=profile,
                            epistemic_scope=epistemic_scope,
                            shbt_pack_blake3=shbt_pack_digest,
                        )
                    except ConfigError as exc:
                        return f"{exc.code}: {exc.message}"
                    except ValueError as exc:
                        return str(exc)[:300]
                    # zero-token capability preflight: an operator outside the live registry (or an indexed sum) in a locked formula
                    # is refused HERE with ranked guidance instead of burning Falsum cycles on a law that cannot certify
                    found = [f for x in (*d.objectives, *d.constraints) for f in blocking_findings(x.definition_expr or "")]
                    found += [f for g in d.governing_equations for f in (*blocking_findings(g.lhs_expr), *blocking_findings(g.rhs_expr))]
                    if found:
                        return "LOCK_UNSUPPORTED_OPERATOR: " + " | ".join(ranked_hints(found))
                    lost = check_numeric_fidelity(d, goal)
                    if lost:
                        return ("LOCK_NUMERIC_FIDELITY: these numbers from the goal are missing or changed in the lock: "
                                + "; ".join(lost) + ". Copy every number of the goal exactly (convert only by the unit's "
                                "scale); do not round, rewrite fractions or invent values.")
                    ph = placeholder_constants(d, goal)
                    if ph:
                        return ("LOCK_PLACEHOLDER_CONSTANT: these constants were locked as the placeholder 1 but the goal states "
                                "no such value: " + "; ".join(ph) + ". Use the numeric value the goal states for each constant; "
                                "never invent a value or default to 1.")
                    # Fix 1: a closed box for an auxiliary variable the goal does not bound must not contain a pole or a
                    # strict-boundary collision (zero-LLM probe of the locked definitions over the box corners/midpoints)
                    report = check_domain_wellposedness(d, goal)
                    if report.issues:
                        domain_state["flagged"] = True
                        init_diag(ws, db, run_id, "LOCK_DOMAIN_PREFLIGHT", {
                            "issues": [{"kind": i.kind, "where": i.where, "detail": i.detail[:200]} for i in report.issues[:6]],
                            "action": "llm_repair_requested"})
                        return domain_diagnostic(d, goal, report)
                    return None

                def _repair_domain(d: Any) -> Any:
                    """A draft is first flagged by `_validate_draft`, and its exact diagnostic goes back to the translator (one
                    bounded repair pass). Only a LATER draft that still carries the defect is repaired deterministically:
                    un-stated endpoints of attributable defects move inward, on the record."""
                    d, symbols = rename_reserved_symbols(d)
                    if symbols:
                        init_diag(ws, db, run_id, "LOCK_RESERVED_SYMBOL_RENAMED", {"renamed": symbols, "action": "deterministic_rename"})
                        _log("INIT_LOCK: renamed identifiers the verifier reserves (" + ", ".join(f"{a} -> {b}" for a, b in symbols.items())
                             + ") so every law over them can certify")
                    if not domain_state["flagged"]:
                        return d
                    fixed, notes = repair_auxiliary_bounds(d, goal)
                    if notes:
                        init_diag(ws, db, run_id, "LOCK_DOMAIN_REPAIRED", {"notes": notes, "action": "deterministic_trim"})
                        _log("INIT_LOCK: trimmed open endpoints of un-stated auxiliary bounds that made the box singular: "
                             + "; ".join(n.split(" (")[0] for n in notes))
                    return fixed

                parent_spec = getattr(inherited, "parent_task_spec", None)
                try:
                    if parent_spec:
                        draft = _revise_lock(ws, db, run_id, init_agent, goal, parent_spec, profile, epistemic_scope,
                                             shbt_pack_digest)
                    else:
                        draft = init_agent.init_lock(
                            goal,
                            {
                                "instructions": (
                                    "ids lowercase snake_case; SI or derived unit labels like 'm', 'm^2', 'K', 'W', "
                                    "'W/(m^2*K)', '1'"
                                )
                            },
                            validate=_validate_draft,
                            repair=_repair_domain,
                        )
                finally:
                    gov0.recover_orphaned_reservations()
                task = draft_to_task_spec(
                    draft,
                    goal,
                    physics_profile=profile,
                    epistemic_scope=epistemic_scope,
                    shbt_pack_blake3=shbt_pack_digest,
                )

            with db.begin_immediate() as cur:
                cur.execute(
                    "INSERT INTO runs (run_id, task_lock_digest, task_spec_json, budget_limits_json, fsm_state, "
                    "started_at_utc, updated_at_utc) VALUES (?,?,?,?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET "
                    "task_lock_digest=excluded.task_lock_digest, task_spec_json=excluded.task_spec_json, "
                    "budget_limits_json=excluded.budget_limits_json, fsm_state=excluded.fsm_state, "
                    "updated_at_utc=excluded.updated_at_utc",
                    (
                        run_id,
                        task.task_lock_blake3,
                        task.model_dump_json(),
                        limits.model_dump_json(),
                        "INIT",
                        utc_now(),
                        utc_now(),
                    ),
                )
            if emit_web_phases:
                _emit_web_event(
                    ws,
                    "WEB_PHASE",
                    {
                        "phase": "init_lock_done",
                        "run_id": run_id,
                        "n_objectives": len(task.objectives),
                        "n_design_variables": len(task.design_variables),
                        "n_constraints": len(task.constraints),
                    },
                )
            _log(f"TaskSpec {task.task_id} locked (0x10 {task.task_lock_blake3[:16]}); run {run_id}")
            row = latest_run(db)
            fsm, _, _ = assembler(
                ws,
                db,
                row,
                provider=provider,
                reasoning_model=reasoning_model,
                fast_model=fast_model,
                cargo_target_dir=cargo_target_dir,
                pricing=pricing,
                cancel_check=cancel_check,
                inherited=inherited,
            )
            verdict = fsm.run()
            if verdict not in TERMINAL_STATES:
                refresh_documents(ws, db, run_id)
            else:
                _post_run_tech_spec(ws, db, tech_spec, _log)
                _recover_post_run_reservations(fsm, _log)
            return _build_outcome(fsm, verdict)
        finally:
            db.close()


def resume_run(
    ws: Path,
    *,
    budget_overrides: Mapping[str, Any] | None = None,
    pricing: Mapping[str, ModelPricingRate],
    provider: str | None = None,
    reasoning_model: str | None = None,
    fast_model: str | None = None,
    cargo_target_dir: str | Path | None = None,
    cancel_check: Callable[[], str | None] | None = None,
    inherited: Any = None,
    assembler: Callable[..., tuple[Any, Any, Any]] = assemble_fsm,
    emit_web_phases: bool = False,
    log: Callable[[str], None] | None = None,
    tech_spec: Any = None,
) -> RunOutcome:
    """Resume an existing run from its last committed SQLite state (`tech_spec`: see `start_run`)."""
    from ..control.fsm import TERMINAL_STATES
    from ..docs_writer.reporter import refresh_documents
    from ..storage.state_db import utc_now

    ws = Path(ws).resolve()
    art = ws / ART
    _log = log or (lambda msg: print(f"[artifax] {msg}", file=sys.stderr))
    if not art.is_dir():
        raise ConfigError("NO_RUN_IN_WORKSPACE", "no .artifax directory in this workspace")
    with RunLock(art):
        db = open_db(ws, read_only=False)
        try:
            row = latest_run(db)
            verify_resume_integrity(ws, db, row)
            merged_limits, limits_changed = merge_limits(row["budget_limits_json"], budget_overrides or {})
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
                        (
                            merged_limits.model_dump_json(),
                            next_state,
                            json.dumps(ctx, sort_keys=True, default=str),
                            term,
                            utc_now(),
                            row["run_id"],
                        ),
                    )
                row = latest_run(db)
            fsm, _, gov = assembler(
                ws,
                db,
                row,
                provider=provider,
                reasoning_model=reasoning_model,
                fast_model=fast_model,
                cargo_target_dir=cargo_target_dir,
                pricing=pricing,
                cancel_check=cancel_check,
                inherited=inherited,
            )
            promoted = gov.recover_orphaned_reservations()
            if promoted:
                _log(f"recovered {promoted} orphaned reservation(s) as CRASH_CHARGED")
                if emit_web_phases:
                    _emit_web_event(ws, "WEB_RECOVERED", {"promoted": promoted, "run_id": row["run_id"]})
            _log(f"resuming {row['run_id']} from {row['fsm_state']} at cycle {row['current_cycle']}")
            verdict = fsm.run()
            if verdict not in TERMINAL_STATES:
                refresh_documents(ws, db, row["run_id"])
            else:
                _post_run_tech_spec(ws, db, tech_spec, _log)
                _recover_post_run_reservations(fsm, _log)
            return _build_outcome(fsm, verdict)
        finally:
            db.close()
