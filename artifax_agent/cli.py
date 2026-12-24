"""`artifax` command line (Layer 5).

stdout carries exactly one machine-readable JSON document per command (or nothing, for `run`/`resume` beyond the final
summary); every human progress line goes to stderr. Exit codes are deterministic:

    0 certified success | 2 definitive infeasibility | 3 budget exhausted | 4 stalled circuit breaker
    5 CLI or configuration error | 6 integrity or tamper error | 7 sandbox or toolchain error
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Sequence

from .governance.budget_governor import budget_stop_reason
from .schemas.budget import BudgetLimits, ModelPricingRate
from .schemas.errors import ArtifaxError, ConfigError, ExitCode
from .schemas.falsum_envelope import BudgetExceededAbort
from .service import ART, DB_NAME, LEDGER_NAME, LOCK_NAME
from .service.assemble import assemble_fsm
from .service.lifecycle import (
    init_diag as _init_diag,
    merge_limits as _merge_limits_dict,
    resume_run,
    start_run,
    verify_resume_integrity as _verify_resume_integrity,
)
from .service.lock import (
    draft_to_task_spec,
    q7 as _q7,
    validate_symbolic_constraints as _validate_symbolic_constraints,
)
from .service.locking import RunLock as _RunLock
from .service.pricing import load_pricing as _load_pricing
from .service.readonly import (
    active_ir as _active_ir,
    audit_workspace,
    emit_sim_files,
    latest_run as _latest_run,
    open_db as _open_db,
    probe_build_dir,
    reading as _reading,
    status_doc,
)

#: Test seam: a `client_factory(provider=, model=, tier=, budget_hook=)` used for TECH_SPEC.md instead of a live client.
_TECH_SPEC_CLIENT_FACTORY: Any = None

__all__ = [
    "main",
    "build_parser",
    "draft_to_task_spec",
    "audit_workspace",
    "cmd_resume",
    "_load_pricing",
    "_RunLock",
    "_assemble",
]


# ------------------------------------------------------------------------------------------------- helpers
def _out(doc: Any) -> None:
    sys.stdout.write(json.dumps(doc, indent=1, sort_keys=True, default=str) + "\n")
    sys.stdout.flush()


def _err(msg: str) -> None:
    print(f"[artifax] {msg}", file=sys.stderr)


def _ws(args: argparse.Namespace) -> Path:
    return Path(args.workspace).resolve()


def _limits(args: argparse.Namespace) -> BudgetLimits:
    kw: dict[str, Any] = {}
    for flag, field_name in (
        ("max_cost_usd", "max_cost_usd"),
        ("max_cycles", "max_cycles"),
        ("max_wall_clock_s", "max_wall_clock_s"),
        ("max_input_tokens", "max_total_input_tokens"),
        ("max_output_tokens", "max_total_output_tokens"),
        ("max_tokens_per_cycle", "max_tokens_per_cycle"),
    ):
        v = getattr(args, flag, None)
        if v is not None:
            kw[field_name] = v
    try:
        return BudgetLimits(**kw)
    except ValueError as exc:
        raise ConfigError("BUDGET_LIMITS_INVALID", str(exc)[:200]) from exc


def _merge_resume_limits(existing_json: str, args: argparse.Namespace) -> tuple[BudgetLimits, bool]:
    overrides = {
        flag: getattr(args, flag, None)
        for flag in (
            "max_cost_usd",
            "max_cycles",
            "max_wall_clock_s",
            "max_input_tokens",
            "max_output_tokens",
            "max_tokens_per_cycle",
        )
    }
    return _merge_limits_dict(existing_json, overrides)


# ---------------------------------------------------------------------------------------------- run/resume
def _assemble(ws: Path, db: Any, run_row: Any, args: argparse.Namespace, pricing: dict[str, ModelPricingRate]):
    return assemble_fsm(
        ws,
        db,
        run_row,
        provider=args.provider,
        reasoning_model=args.reasoning_model,
        fast_model=args.fast_model,
        cargo_target_dir=getattr(args, "cargo_target_dir", None),
        pricing=pricing,
        init_max_output_tokens=getattr(args, "init_max_output_tokens", None),
    )


def _tech_spec_options(args: argparse.Namespace, pricing: dict[str, ModelPricingRate]) -> Any:
    """Post-run TECH_SPEC.md settings; `--no-tech-spec` disables the step entirely."""
    from .service.tech_spec_service import TechSpecOptions

    return TechSpecOptions(
        enabled=not bool(getattr(args, "no_tech_spec", False)),
        provider=getattr(args, "provider", None),
        fast_model=getattr(args, "fast_model", None),
        pricing=pricing,
        cargo_target_dir=getattr(args, "cargo_target_dir", None),
        client_factory=_TECH_SPEC_CLIENT_FACTORY,
    )


def _emit_outcome(outcome: Any, ws: Path | None = None) -> int:
    doc = {
        "run_id": outcome.run_id,
        "verdict": outcome.verdict,
        "exit_code": outcome.exit_code,
        "cycles": outcome.cycles,
        "reason": outcome.reason,
        "remaining_usd": outcome.remaining_usd,
        "dossier": "DESIGN_DOSSIER.md",
        "progress_log": "PROGRESS_LOG.md",
    }
    if ws is not None and (ws / "TECH_SPEC.md").is_file():
        doc["tech_spec"] = "TECH_SPEC.md"
    _out(doc)
    return int(outcome.exit_code)


def cmd_run(args: argparse.Namespace) -> int:
    ws = _ws(args)
    if sum(x is not None for x in (args.goal, args.goal_file, args.task_spec)) != 1:
        raise ConfigError("GOAL_REQUIRED", "give exactly one of --goal, --goal-file or --task-spec")
    pricing = _load_pricing(args.pricing)
    limits = _limits(args)
    goal = None
    task_spec_raw = None
    if args.task_spec:
        task_spec_raw = json.loads(Path(args.task_spec).read_text(encoding="utf-8"))
    else:
        goal = args.goal if args.goal is not None else Path(args.goal_file).read_text(encoding="utf-8")

    if goal is not None:
        # Admission preflight: adaptive clamping can make tight caps viable, but a cap below the floor of one
        # reasoning call plus one translation call is impossible. Fail before creating a doomed provisional run.
        from .control.llm_agent import resolve_tier_config
        from .governance.budget_governor import estimate_min_lock_budget_usd

        tiers = resolve_tier_config(provider=args.provider, reasoning_model=args.reasoning_model,
                                    fast_model=args.fast_model)
        min_required = estimate_min_lock_budget_usd(
            pricing, tiers.reasoning_model, tiers.fast_model, len(goal),
            pricing_safety_multiplier=limits.pricing_safety_multiplier)
        if float(limits.max_cost_usd) < min_required:
            exc = BudgetExceededAbort(
                "cost_usd", min_required, float(limits.max_cost_usd),
                f"budget cap below INIT_LOCK minimum: min_required_usd={min_required:.6f}")
            exc.min_required_usd = min_required  # type: ignore[attr-defined]
            raise exc

    def _cli_assembler(w, db, row, **kw):
        return _assemble(w, db, row, args, kw["pricing"])

    outcome = start_run(
        ws,
        goal=goal,
        task_spec_raw=task_spec_raw,
        physics_profile=getattr(args, "physics_profile", "standard"),
        limits=limits,
        pricing=pricing,
        provider=args.provider,
        reasoning_model=args.reasoning_model,
        fast_model=args.fast_model,
        cargo_target_dir=getattr(args, "cargo_target_dir", None),
        assembler=_cli_assembler,
        log=_err,
        tech_spec=_tech_spec_options(args, pricing),
        init_max_output_tokens=getattr(args, "init_max_output_tokens", None),
    )
    return _emit_outcome(outcome, ws)


def cmd_resume(args: argparse.Namespace) -> int:
    ws = _ws(args)
    pricing = _load_pricing(args.pricing)
    overrides = {
        flag: getattr(args, flag, None)
        for flag in (
            "max_cost_usd",
            "max_cycles",
            "max_wall_clock_s",
            "max_input_tokens",
            "max_output_tokens",
            "max_tokens_per_cycle",
        )
    }

    def _cli_assembler(w, db, row, **kw):
        return _assemble(w, db, row, args, kw["pricing"])

    outcome = resume_run(
        ws,
        budget_overrides=overrides,
        pricing=pricing,
        provider=args.provider,
        reasoning_model=args.reasoning_model,
        fast_model=args.fast_model,
        cargo_target_dir=getattr(args, "cargo_target_dir", None),
        assembler=_cli_assembler,
        log=_err,
        tech_spec=_tech_spec_options(args, pricing),
        init_max_output_tokens=getattr(args, "init_max_output_tokens", None),
    )
    return _emit_outcome(outcome, ws)


def cmd_spec(args: argparse.Namespace) -> int:
    """Generate or refresh TECH_SPEC.md on any existing workspace (JSON summary on stdout, progress on stderr)."""
    from .service.tech_spec_service import generate_for_workspace

    ws = _ws(args)
    doc = generate_for_workspace(
        ws,
        provider=args.provider,
        fast_model=args.fast_model,
        pricing=_load_pricing(args.pricing),
        max_cost_usd=args.max_cost_usd,
        force=bool(args.force),
        cargo_target_dir=getattr(args, "cargo_target_dir", None),
        client_factory=_TECH_SPEC_CLIENT_FACTORY,
        progress=_err,
    )
    _out({k: v for k, v in doc.items() if k != "meta"} | {"meta": doc.get("meta")})
    return 0


# ----------------------------------------------------------------------------------------- read-only commands
def cmd_status(args: argparse.Namespace) -> int:
    _out(status_doc(_ws(args)))
    return 0


def cmd_simulate(args: argparse.Namespace) -> int:
    from .sim.cargo_driver import build_simulator, run_simulator

    ws = _ws(args)
    with _reading(ws) as db:               # nothing is added to the workspace, not even SQLite side files
        ir = _active_ir(db, _latest_run(db))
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
    # built from the active model in a private cache outside the workspace; an unchanged build is reused
    binary = build_simulator(ir, probe_build_dir(ws, ir.model_blake3), target_dir=target).binary
    if args.optimize:
        res = run_simulator(binary, {"cmd": "optimize", "seed": args.seed, "population": 32, "generations": 25})
    else:
        res = run_simulator(binary, {"cmd": "probe", "points": [point]})
    _out({"model_blake3": ir.model_blake3, "request": "optimize" if args.optimize else "probe", "result": res})
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    ws = _ws(args)
    db = _open_db(ws, read_only=True)
    try:
        ir = _active_ir(db, _latest_run(db))
    finally:
        db.close()
    out = Path(args.out).resolve()
    if out.exists() and any(out.iterdir()):
        raise ConfigError("EXPORT_DIR_NOT_EMPTY", out.name)
    files = emit_sim_files(ir, args.lang)
    for rel, text in sorted(files.items()):
        p = out / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")
    _out({"model_blake3": ir.model_blake3, "lang": args.lang, "files": sorted(files)})
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    rep = audit_workspace(_ws(args))
    # Preserve CLI output keys cleanly
    _out(rep)
    return 0 if rep["passed"] else int(ExitCode.EXIT_INTEGRITY_OR_TAMPER_ERROR)


def _is_loopback_host(host: str) -> bool:
    h = host.strip().lower().strip("[]")
    return h in ("127.0.0.1", "localhost", "::1")


def cmd_serve(args: argparse.Namespace) -> int:
    """Launch the Artifax Web Workspace server (requires optional `[web]` extra)."""
    try:
        import fastapi  # noqa: F401
        import uvicorn
    except ImportError as exc:
        raise ConfigError(
            "WEB_EXTRA_MISSING",
            'Web dependencies are not installed. Install with: pip install "artifax-agent[web]"',
        ) from exc

    token = os.environ.get("ARTIFAX_API_TOKEN") or None
    if not _is_loopback_host(args.host) and not token:
        raise ConfigError(
            "SERVE_NONLOOPBACK_REQUIRES_TOKEN",
            "binding to a non-loopback host requires ARTIFAX_API_TOKEN in the environment",
        )

    projects_dir = Path(args.projects_dir).resolve()
    try:
        projects_dir.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(projects_dir, 0o700)
    except OSError as exc:
        raise ConfigError("PROJECTS_DIR_UNUSABLE", str(exc)[:200]) from exc

    from .web.config import WebConfig
    from .web.server import create_app

    cfg = WebConfig.from_cli(
        projects_dir=projects_dir,
        host=args.host,
        port=args.port,
        provider=args.provider,
        reasoning_model=args.reasoning_model,
        fast_model=args.fast_model,
        init_max_output_tokens=getattr(args, "init_max_output_tokens", None),
        pricing_path=args.pricing,
        cargo_target_dir=args.cargo_target_dir,
        runner=args.runner,
        max_concurrent_runs=args.max_concurrent_runs,
        planner_max_cost_usd=args.planner_max_cost_usd,
        token=token,
        allow_hosts=tuple(args.allow_host or ()),
        stop_workers_on_exit=bool(getattr(args, "stop_workers_on_exit", False)),
    )
    app = create_app(cfg)
    project_count = len(app.state.store.list_projects(include_archived=True)[0])
    url = f"http://{args.host}:{args.port}"
    _out({"serving": url, "projects": project_count, "runner": cfg.runner})
    if args.open and _is_loopback_host(args.host):
        import threading
        import webbrowser

        threading.Timer(0.6, webbrowser.open, args=(url,)).start()
    uvicorn.run(app, host=args.host, port=args.port, access_log=False, log_level="warning",
                timeout_graceful_shutdown=int(args.graceful_shutdown_s))  # SSE streams must not block SIGTERM
    return 0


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
    p.add_argument("--init-max-output-tokens", type=int,
                   help="explicit per-call output-token ceiling for INIT_LOCK (adaptive budget clamping may lower it)")
    p.add_argument(
        "--pricing",
        help="JSON pricing file {model_id: {input_usd_per_1m, output_usd_per_1m}} "
        "(else ARTIFAX_PRICING_FILE); unknown models fail closed",
    )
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
    r.add_argument(
        "--physics-profile",
        choices=("standard", "shbt", "auto-frontier"),
        default="standard",
        help="physics profile: standard (default, zero SHBT), shbt (opt-in sealed shbt_pack.v1), "
        "or auto-frontier (standard first, escalates to SHBT only on certified 0x17 infeasibility)",
    )
    _budget_flags(r)
    r.add_argument("--no-tech-spec", action="store_true",
                   help="skip the post-run Flash-synthesized TECH_SPEC.md (DESIGN_DOSSIER.md is unaffected)")
    r.set_defaults(func=cmd_run)

    rs = sub.add_parser("resume", help="resume the workspace's run from its last committed state")
    ws_flag(rs)
    _llm_flags(rs)
    _budget_flags(rs)
    rs.add_argument("--no-tech-spec", action="store_true",
                    help="skip the post-run Flash-synthesized TECH_SPEC.md (DESIGN_DOSSIER.md is unaffected)")
    rs.set_defaults(func=cmd_resume)

    sp = sub.add_parser("spec", help="generate or refresh the grounded Flash-synthesized TECH_SPEC.md (never alters the seal)")
    ws_flag(sp)
    _llm_flags(sp)
    sp.add_argument("--force", action="store_true", help="regenerate even if TECH_SPEC.md is current")
    sp.add_argument("--max-cost-usd", type=float, default=0.05,
                    help="incremental Flash spend allowance for this command in USD (default: 0.05)")
    sp.set_defaults(func=cmd_spec)

    st = sub.add_parser("status", help="read-only JSON status (safe while a run is active)")
    ws_flag(st)
    st.add_argument("--json", action="store_true", help="emit machine-readable JSON (always enabled)")
    st.set_defaults(func=cmd_status)

    sm = sub.add_parser("simulate", help="probe or optimize the active certified simulator")
    ws_flag(sm)
    sm.add_argument(
        "--point",
        "--params",
        dest="point",
        action="append",
        metavar="NAME=VALUE",
        help="design variable value (repeatable or comma-separated)",
    )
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

    sv = sub.add_parser("serve", help="launch the local Artifax Web Workspace")
    sv.add_argument("--projects-dir", required=True, help="directory holding Artifax project workspaces")
    sv.add_argument("--host", default="127.0.0.1", help="bind address (default: 127.0.0.1)")
    sv.add_argument("--port", type=int, default=8000, help="TCP port (default: 8000)")
    sv.add_argument("--open", action="store_true", help="open default browser after starting (localhost only)")
    _llm_flags(sv)
    sv.add_argument("--runner", choices=("process", "thread"), default="process", help="worker runner backend")
    sv.add_argument("--max-concurrent-runs", type=int, default=2, help="max simultaneous active runs (default: 2)")
    sv.add_argument(
        "--planner-max-cost-usd",
        type=float,
        default=0.50,
        help="daily UTC planner budget cap in USD (default: 0.50)",
    )
    sv.add_argument("--allow-host", action="append", default=[], help="additional allowed Host header value")
    sv.add_argument("--graceful-shutdown-s", type=float, default=5.0,
                    help="seconds uvicorn waits for open SSE streams before closing them on SIGTERM (default: 5)")
    sv.add_argument("--stop-workers-on-exit", action="store_true", help="terminate worker processes on server shutdown")
    sv.set_defaults(func=cmd_serve)
    return ap


def _emit_error(code: str, message: str, exit_code: int) -> None:
    """The single machine-readable stdout document of a failed command (README: stdout is always one JSON document)."""
    print(json.dumps({"ok": False, "error_code": code, "message": message, "exit_code": exit_code}, sort_keys=True))


def main(argv: Sequence[str] | None = None) -> int:
    from .control.llm_agent import TranslationFailed

    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except ArtifaxError as exc:
        _err(f"{type(exc).__name__} {exc.code}: {exc.message}")
        _emit_error(exc.code, exc.message, int(exc.exit_code))
        return int(exc.exit_code)
    except BudgetExceededAbort as exc:  # only reachable before the FSM exists (INIT_LOCK); the FSM checkpoints itself
        detail = f"{budget_stop_reason(exc.axis)} before the TaskSpec was locked"
        min_required = getattr(exc, "min_required_usd", None)
        if min_required is not None:
            detail += f"; min_required_usd={float(min_required):.6f}"
        elif str(exc):
            detail += f"; {str(exc)}"
        _err(detail)
        _emit_error("BUDGET_EXHAUSTED_BEFORE_LOCK", detail, int(ExitCode.EXIT_BUDGET_EXHAUSTED))
        return int(ExitCode.EXIT_BUDGET_EXHAUSTED)
    except TranslationFailed as exc:
        # P2-10: a failed INIT_LOCK is a configuration/goal problem, not a stalled design loop; never exit silently
        _err(f"translation failed at {exc.step}: {exc.error[:300]}")
        _emit_error(f"{exc.step}_TRANSLATION_FAILED", exc.error[:600], int(ExitCode.EXIT_CLI_OR_CONFIG_ERROR))
        return int(ExitCode.EXIT_CLI_OR_CONFIG_ERROR)
    except (OSError, ValueError) as exc:
        _err(f"configuration error: {type(exc).__name__}: {str(exc)[:300]}")
        _emit_error("CONFIG_ERROR", f"{type(exc).__name__}: {str(exc)[:300]}", int(ExitCode.EXIT_CLI_OR_CONFIG_ERROR))
        return int(ExitCode.EXIT_CLI_OR_CONFIG_ERROR)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
