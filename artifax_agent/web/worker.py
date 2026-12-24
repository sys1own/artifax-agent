"""Subprocess / thread worker entry point for background Artifax runs (§4.1)."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable, Mapping

from hypo_verify.llm.errors import redact_secrets

from ..governance.budget_governor import budget_stop_reason
from ..control.diagnostics import complete_sentences
from ..control.llm_agent import TranslationFailed
from ..schemas.budget import BudgetLimits, ModelPricingRate
from ..schemas.errors import ArtifaxError, ExitCode
from ..schemas.falsum_envelope import BudgetExceededAbort
from ..service import ART
from ..service.assemble import assemble_fsm
from ..service.lifecycle import resume_run, start_run
from ..service.lineage import InheritedContext
from ..service.locking import CancelFlag
from ..service.pricing import load_pricing
from ..service.readonly import audit_workspace, never_locked, status_doc
from ..storage.state_db import utc_now
from .assumptions import record_sealed_run
from .project_store import ALLOWED_INTENTS
from .revision_scope import revision_guard, sealed_parent

__all__ = ["run_job", "main"]

_MESSAGE_CHARS = 600     # a whole sentence or two; the journal keeps the full detail


def _append_journal(ws: Path, kind: str, payload: Mapping[str, Any]) -> None:
    art = Path(ws) / ART
    art.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"ts": utc_now(), "kind": kind, **payload}, sort_keys=True, default=str)
    with open(art / "events.jsonl", "a", encoding="utf-8", newline="\n") as fh:
        fh.write(line + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def _safe_audit(ws: Path) -> dict[str, Any] | None:
    try:
        rep = audit_workspace(ws)
        failed = [k for k, v in rep["checks"].items() if not v]
        return {"ok": bool(rep["passed"]), "failed": failed}
    except Exception:
        return None


def _mark_crashed(ws: Path, code: str, message: str) -> None:
    (ws / ART / "web").mkdir(parents=True, exist_ok=True)
    (ws / ART / "web" / "crashed.json").write_text(
        json.dumps({"ts": utc_now(), "code": code, "message": message[:_MESSAGE_CHARS]}, sort_keys=True), encoding="utf-8")


def _failure_report(exc: Exception, *, unlocked: bool) -> tuple[str, str, str]:
    """(code, plain user message, exit kind). A request that could not be locked, or a follow-up that was refused, is an
    expected rejection, not a crash; the full detail goes to the journal."""
    if isinstance(exc, TranslationFailed) and exc.step == "INIT_LOCK":
        code, detail, kind = exc.code or "INIT_LOCK_REJECTED", exc.error, "rejected"
    elif isinstance(exc, ArtifaxError):
        code, detail = exc.code, exc.message
        kind = "rejected" if unlocked and exc.exit_code == ExitCode.EXIT_CLI_OR_CONFIG_ERROR else "crashed"
    else:
        code, detail, kind = "WORKER_ERROR", f"{type(exc).__name__}: {exc}", "crashed"
    lead = "No design run was started: the request could not be locked into a task. " if kind == "rejected" else ""
    return code, complete_sentences(redact_secrets(f"{lead}{code}: {detail}"), _MESSAGE_CHARS), kind


def _spent_usd(ws: Path) -> float:
    """Reconciled spend (SQLite == ledger) so `WEB_RUN_ENDED.spent_usd` is exact on every exit path, crashes included."""
    try:
        return round(float(status_doc(ws).get("spend_usd") or 0.0), 6)
    except Exception:
        return 0.0


def _next_intents_for(verdict: str | None, *, paused: bool) -> list[str]:
    if paused:
        return list(ALLOWED_INTENTS["PAUSED"])
    vmap = {
        "GOAL_ACHIEVED_CERTIFIED": "CERTIFIED_GOAL",
        "PARETO_CONVERGED_CERTIFIED": "CERTIFIED_PARETO",
        "FRONTIER_EXHAUSTED_CERTIFIED": "CERTIFIED_PARETO",
        "DEFINITIVE_INFEASIBILITY_CERTIFIED": "CERTIFIED_INFEASIBLE",
        "CONDITIONAL_INFEASIBILITY_CERTIFIED": "CERTIFIED_INFEASIBLE",
        "BUDGET_EXHAUSTED_CHECKPOINTED": "BUDGET_CAPPED",
        "STALLED_CIRCUIT_BREAKER": "STALLED",
        "FATAL_INTEGRITY_HALT": "HALTED_INTEGRITY",
        "FATAL_TOOLCHAIN_HALT": "HALTED_TOOLCHAIN",
    }
    st = vmap.get(verdict or "", "PAUSED")
    return list(ALLOWED_INTENTS.get(st, []))


def _tech_spec_available(ws: Path) -> bool:
    return (Path(ws) / "TECH_SPEC.md").is_file()


def run_job(
    ws: Path,
    job: Mapping[str, Any],
    *,
    pricing: Mapping[str, ModelPricingRate] | None = None,
    assembler: Callable[..., tuple[Any, Any, Any]] | None = None,
    tech_spec_client_factory: Callable[..., Any] | None = None,
) -> int:
    """Execute one run or resume job described by `.artifax/web/job.json`."""
    ws = Path(ws).resolve()
    cancel_flag = CancelFlag(ws)
    cancel_flag.clear()
    (ws / ART / "web" / "crashed.json").unlink(missing_ok=True)  # a fresh job supersedes an earlier crash marker
    intent = str(job.get("intent") or "start")
    parent_id = job.get("parent_project_id")
    mode = str(job.get("directive_mode") or "goal")
    _append_journal(ws, "WEB_RUN_STARTED", {"intent": intent, "mode": mode, "parent_id": parent_id})

    resolved_pricing: Mapping[str, ModelPricingRate] = pricing if pricing is not None else {}
    if not resolved_pricing:
        pricing_path = job.get("pricing_path")
        if pricing_path:
            resolved_pricing = load_pricing(pricing_path)
        elif job.get("pricing_inline"):
            resolved_pricing = {
                mid: ModelPricingRate.model_validate(r) for mid, r in job["pricing_inline"].items()
            }

    inherited = None
    inherited_path = ws / ART / "web" / "inherited_context.json"
    if inherited_path.is_file():
        try:
            inherited = InheritedContext.model_validate_json(inherited_path.read_text(encoding="utf-8"))
        except Exception:
            inherited = None

    from ..service.tech_spec_service import TechSpecOptions

    spec_opts = TechSpecOptions(
        enabled=bool(job.get("tech_spec", True)),
        provider=job.get("provider"),
        fast_model=job.get("fast_model"),
        pricing=resolved_pricing,
        cargo_target_dir=job.get("cargo_target_dir"),
        client_factory=tech_spec_client_factory,
    )
    asm = assembler or assemble_fsm
    try:
        if intent == "resume":
            outcome = resume_run(
                ws,
                budget_overrides=job.get("budget_overrides") or {},
                pricing=resolved_pricing,
                provider=job.get("provider"),
                reasoning_model=job.get("reasoning_model"),
                fast_model=job.get("fast_model"),
                init_max_output_tokens=job.get("init_max_output_tokens"),
                cargo_target_dir=job.get("cargo_target_dir"),
                cancel_check=cancel_flag,
                inherited=inherited,
                assembler=asm,
                emit_web_phases=True,
                tech_spec=spec_opts,
            )
        else:
            limits = BudgetLimits.model_validate(job["limits"])
            guard: dict[str, Any] = {}
            parent_spec = getattr(inherited, "parent_task_spec", None)
            if parent_spec:
                guard["revision_guard"] = revision_guard(sealed_parent(parent_spec)[1])
            outcome = start_run(
                ws,
                **guard,
                goal=job.get("goal"),
                task_spec_raw=job.get("task_spec_raw"),
                physics_profile=str(job.get("physics_profile") or "standard"),
                limits=limits,
                pricing=resolved_pricing,
                provider=job.get("provider"),
                reasoning_model=job.get("reasoning_model"),
                fast_model=job.get("fast_model"),
                init_max_output_tokens=job.get("init_max_output_tokens"),
                cargo_target_dir=job.get("cargo_target_dir"),
                cancel_check=cancel_flag,
                inherited=inherited,
                assembler=asm,
                emit_web_phases=True,
                tech_spec=spec_opts,
            )
            record_sealed_run(ws, str(job.get("goal") or ""))
        spent = 0.0
        try:
            spent = float(status_doc(ws).get("spend_usd") or 0.0)
        except Exception:
            pass
        exit_kind = "paused" if outcome.paused else ("stopped" if "USER_STOP" in outcome.reason else "finished")
        _append_journal(
            ws,
            "WEB_RUN_ENDED",
            {
                "exit": exit_kind,
                "run_id": outcome.run_id,
                "verdict": None if outcome.paused else outcome.verdict,
                "reason": redact_secrets(outcome.reason)[:200],
                "cycles": outcome.cycles,
                "spent_usd": round(spent, 6),
                "audit": _safe_audit(ws),
                "tech_spec": _tech_spec_available(ws),
                "next": _next_intents_for(None if outcome.paused else outcome.verdict, paused=outcome.paused),
            },
        )
        return 0 if outcome.paused else int(outcome.exit_code)
    except BudgetExceededAbort as exc:
        reason = "stopped by user (USER_STOP)" if exc.axis == "user_stop" else budget_stop_reason(exc.axis)
        unlocked = never_locked(ws)     # stopped during INIT_LOCK: no verdict and nothing to resume
        _append_journal(
            ws,
            "WEB_RUN_ENDED",
            {
                "exit": "stopped" if exc.axis == "user_stop" else "finished",
                "verdict": None if unlocked else "BUDGET_EXHAUSTED_CHECKPOINTED",
                "locked": not unlocked,
                "reason": reason,
                "cycles": 0,
                "spent_usd": _spent_usd(ws),
                "audit": _safe_audit(ws),
                "next": list(ALLOWED_INTENTS["INIT_INTERRUPTED" if unlocked else "BUDGET_CAPPED"]),
            },
        )
        return int(ExitCode.EXIT_BUDGET_EXHAUSTED)
    except Exception as exc:
        unlocked = never_locked(ws)
        code, msg, kind = _failure_report(exc, unlocked=unlocked)
        _append_journal(ws, "WEB_ERROR", {"code": code, "message": msg, "retryable": code == "WORKER_ERROR",
                                          "detail": redact_secrets(f"{type(exc).__name__}: {exc}")[:4000]})
        _mark_crashed(ws, code, msg)
        _append_journal(
            ws,
            "WEB_RUN_ENDED",
            {
                "exit": kind,
                "verdict": None,
                "reason": msg,
                "cycles": 0,
                "spent_usd": _spent_usd(ws),
                "audit": _safe_audit(ws),
                "next": ["start"] if unlocked else ["resume", "iterate", "ask"],
            },
        )
        return int(exc.exit_code if isinstance(exc, ArtifaxError) else ExitCode.EXIT_CLI_OR_CONFIG_ERROR)
    finally:
        cancel_flag.clear()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="artifax-web-worker")
    ap.add_argument("--workspace", required=True)
    ap.add_argument("--job", required=True)
    args = ap.parse_args(argv)
    ws = Path(args.workspace).resolve()
    job = json.loads(Path(args.job).read_text(encoding="utf-8"))
    return run_job(ws, job)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
