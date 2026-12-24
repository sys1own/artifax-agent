"""Strict whitelist projector from `.artifax/events.jsonl` lines to human-readable SSE frames (§4.4)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping

from hypo_verify.llm.errors import redact_secrets

from ..control.diagnostics import truncate_words
from ..control.fsm import TERMINAL_STATES
from ..control.input_normalizer import strip_markup
from .project_store import phase_for_state

__all__ = ["ProjectedFrame", "ProjectorContext", "project_event", "sanitize_log_text", "PHASE_OF_STATE"]

_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]+")

PHASE_OF_STATE = {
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

_FRIENDLY_ERROR_CODES = {
    "DOMAIN_GAP": "model domain gap — retrying",
    "UNIT_MISMATCH": "unit mismatch — retrying",
    "WIRING_CYCLE": "cyclic wiring — retrying",
    "PARITY_FAILED": "numerical parity check failed — retrying",
    "CONTRADICTION": "cross-model contradiction — reconciling",
}

_OUTCOME_LABELS = {
    "COMMITTED": "model updated",
    "SUPERSEDED": "component upgraded",
    "REFUTED": "idea refuted and recorded",
    "INFEASIBILITY_CERTIFIED": "infeasibility certified",
    "NO_BOTTLENECK": "no remaining bottlenecks",
    "PROPOSAL_UNTRANSLATABLE": "no usable proposal; nothing was verified",
}

#: verifier rejections of one form that are not about the output format: each has its own fixed one-line reason
_FIDELITY_REASONS = (
    ("e_dropped_regime_branch", "the verification prompt stated a validity range the form did not check "
                                "(E_DROPPED_REGIME_BRANCH)"),
    ("e_numeric_literal_lost", "a number in the verification prompt did not appear in the form (E_NUMERIC_LITERAL_LOST)"),
    ("e_gamed_claim_demotion", "the form did not test the stated claim (E_GAMED_CLAIM_DEMOTION)"),
    ("reserved identifier", "a built-in constant or reserved name was declared as a quantity (E_SCHEMA)"),
)


def _fidelity_reason(error: Any) -> str:
    text = str(error or "").lower()
    return next((reason for marker, reason in _FIDELITY_REASONS if marker in text), "")


_TRANSLATION_SUBJECTS = {
    "PROPOSE_HYPOTHESIS": "the design proposal",
    "PROJECT_TARGET_FORM": "the verification target",
    "INIT_LOCK": "the directive",
    "RECONCILE_CONTRADICTION": "the reconciliation",
    "FEASIBILITY_ASSESSMENT": "the feasibility assessment",
}


def translation_failure_reason(error: Any) -> str:
    """Map an exhausted-translation error onto a short, fixed reason phrase. The raw error (which can echo model output)
    is only inspected here and never copied into the log."""
    text = str(error or "").lower()
    if _fidelity_reason(text):
        return _fidelity_reason(text)
    # verifier dry-compile rejections (Mode B projection) are physics/formulation failures with a fixed code vocabulary, not
    # output-format failures: name the class, never the model's own text
    if "derived_domain_unbounded" in text:
        return "the verifier could not bound a formula (a denominator can cross zero)"
    if "formal_evidence_unverified" in text or "nonzero denominator" in text:
        return "the verifier could not prove a denominator stays nonzero (FORMAL_EVIDENCE_UNVERIFIED)"
    if "verified_falsification" in text or "verifier falsified" in text:
        return "the stated bound did not hold across the full box (VERIFIED_FALSIFICATION)"
    if "l1_unbound_pinned_parameter" in text:
        return "an unlocked parameter was pinned as a fixed number (L1_UNBOUND_PINNED_PARAMETER)"
    if "native_healing_domain_mismatch" in text:
        return "a swept divisor fell below the verifier floor (NATIVE_HEALING_DOMAIN_MISMATCH)"
    if "dimensional_mismatch" in text or "dimension_mismatch" in text:
        return "a formula's units did not balance"
    if "identifiability_failed" in text:
        return "a searched input was not used by the claim"
    if "tautological_target" in text:
        return "the claim was already implied by the declared ranges"
    if "already active" in text:
        return "its component id was already in use"
    if "supersedes_component_id" in text:
        return "it superseded an unknown component"
    if "addresses_bottleneck_id" in text:
        return "it referenced an unknown bottleneck"
    if "should match pattern" in text:
        return "an identifier had an invalid format"
    if "no json" in text or ("json" in text and any(k in text for k in ("parse", "decode", "expect", "invalid"))):
        return "the output was not valid JSON"
    if "reasoning call returned no text" in text or "call1_empty_reasoning" in text:
        return "the reasoning step returned no text"
    if any(k in text for k in ("field required", "should be", "should have", "extra inputs", "missing", "input should",
                               "must be", "must carry", "requires")):
        return "the output did not match the expected schema"
    return "the output failed validation"


def sanitize_log_text(text: str, *, max_len: int = 240) -> str:
    """Redact secrets, strip control characters, collapse whitespace, and cap length."""
    # `$0.01` is money, not a math delimiter: keep any `$` before a digit that does not close a `$...$` pair
    money = re.sub(r"\$(?=\d)(?![^$\n]*?(?<![\s])\$(?!\d))", "\ue000", redact_secrets(str(text or "")))
    cleaned = strip_markup(money).replace("\ue000", "$")
    cleaned = _CTRL_RE.sub(" ", cleaned).replace("\r", " ").replace("\n", " ")
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > max_len:
        cleaned = truncate_words(cleaned, max_len)  # word boundary: never a clipped half-word
    return cleaned or "…"


@dataclass
class ProjectedFrame:
    event_type: str
    data: dict[str, Any]
    ts: str


@dataclass
class ProjectorContext:
    project_id: str
    run_id: str = ""
    scope: str = "STD"
    last_cycle: int = 0
    seen_reasoning_cycles: set[int] = field(default_factory=set)
    cycle_last_ts: dict[int, str] = field(default_factory=dict)
    closed_cycles_emitted: set[int] = field(default_factory=set)
    objective_units: dict[str, str] = field(default_factory=dict)
    flushed_through: int = 0
    last_log_key: tuple[Any, Any] | None = None
    finalize_logged: set[str] = field(default_factory=set)   # v1.6: the terminal verdict line is shown once per stream


def _friendly_code(code: Any) -> str:
    key = str(code or "").strip().upper()
    if key in _FRIENDLY_ERROR_CODES:
        return _FRIENDLY_ERROR_CODES[key]
    if key:
        return key.lower().replace("_", " ")
    return "consistency check issue"


def _log_frame(
    ts: str,
    text: str,
    *,
    level: str = "info",
    phase: str | None = None,
    cycle: int | None = None,
    tag: str | None = None,
) -> ProjectedFrame:
    return ProjectedFrame(
        event_type="log",
        ts=ts,
        data={
            "level": level,
            "phase": phase,
            "cycle": cycle,
            "text": sanitize_log_text(text, max_len=240),
            "count": 1,
            "tag": tag,
        },
    )


def project_closed_cycle(
    ts: str,
    cycle_row: Mapping[str, Any],
    ctx: ProjectorContext,
) -> list[ProjectedFrame]:
    """Project a closed SQLite `cycles` row into a `log` + `cycle_update(closed=True)` pair."""
    c = int(cycle_row.get("cycle_id") or 0)
    if c <= 0 or c in ctx.closed_cycles_emitted:
        return []
    ctx.closed_cycles_emitted.add(c)
    outcome = str(cycle_row.get("outcome") or "completed")
    label = _OUTCOME_LABELS.get(outcome, outcome.lower().replace("_", " "))
    cost = float(cycle_row.get("cost_usd") or 0.0)
    hv = cycle_row.get("hypervolume")
    best = cycle_row.get("best_objectives") if isinstance(cycle_row.get("best_objectives"), dict) else None
    best_part = ""
    if best:
        first_k = next(iter(best))
        unit = ctx.objective_units.get(first_k, "")
        unit_s = f" {unit}" if unit and unit != "1" else ""
        try:
            best_part = f" · best {first_k}={float(best[first_k]):.4g}{unit_s}"
        except (TypeError, ValueError):
            pass
    text = f"Cycle {c} done · {label}{best_part} · ${cost:.2f}"
    lvl = "ok" if outcome in ("COMMITTED", "SUPERSEDED", "INFEASIBILITY_CERTIFIED") else "info"
    return [
        _log_frame(ts, text, level=lvl, phase="evaluate", cycle=c, tag=f"cycle_done:{c}"),
        ProjectedFrame(
            event_type="cycle_update",
            ts=ts,
            data={
                "cycle": c,
                "phase_step": "evaluate",
                "state": "EVALUATE_TERMINATION",
                "closed": True,
                "outcome": outcome,
                "top_bottleneck": str(cycle_row.get("top_bottleneck") or "")[:80] or None,
                "hypervolume": float(hv) if hv is not None else None,
                "best": best,
                "cost_usd": round(cost, 6),
                "tokens_in": int(cycle_row.get("tokens_in") or 0),
                "tokens_out": int(cycle_row.get("tokens_out") or 0),
                "wall_clock_s": float(cycle_row.get("wall_clock_s") or 0.0),
                "scope": ctx.scope,
            },
        ),
    ]


def project_event(line_obj: Mapping[str, Any], ctx: ProjectorContext) -> list[ProjectedFrame]:
    """Strictly project one parsed `events.jsonl` dict into 0..n whitelisted SSE frames."""
    kind = str(line_obj.get("kind") or "")
    ts = str(line_obj.get("ts") or "")
    cycle_raw = line_obj.get("cycle")
    cycle = int(cycle_raw) if isinstance(cycle_raw, int) else ctx.last_cycle
    if isinstance(cycle_raw, int):
        ctx.last_cycle = cycle_raw
        if ts:
            ctx.cycle_last_ts[cycle_raw] = ts
    if line_obj.get("run_id"):
        ctx.run_id = str(line_obj["run_id"])

    if kind == "WEB_RUN_STARTED":
        intent = str(line_obj.get("intent") or "start")
        parent = str(line_obj.get("parent_id") or "")
        if intent == "resume":
            msg = f"Resuming from cycle {cycle}"
        elif intent == "iterate" and parent:
            msg = f"Starting revision of {parent}"
        else:
            msg = "Starting design run (new project)"
        return [_log_frame(ts, msg, level="info", phase="understand", cycle=cycle, tag="web_start")]

    if kind == "WEB_PHASE":
        phase = str(line_obj.get("phase") or "")
        if phase == "init_lock_start":
            return [
                _log_frame(ts, "Understanding your directive…", level="info", phase="understand", cycle=0),
                ProjectedFrame(
                    event_type="cycle_update",
                    ts=ts,
                    data={
                        "cycle": 0,
                        "phase_step": "understand",
                        "state": "INIT_LOCK",
                        "closed": False,
                        "outcome": None,
                        "top_bottleneck": None,
                        "hypervolume": None,
                        "best": None,
                        "cost_usd": 0.0,
                        "tokens_in": 0,
                        "tokens_out": 0,
                        "wall_clock_s": 0.0,
                        "scope": ctx.scope,
                    },
                ),
            ]
        if phase == "init_lock_done":
            no = int(line_obj.get("n_objectives") or 0)
            nv = int(line_obj.get("n_design_variables") or 0)
            nc = int(line_obj.get("n_constraints") or 0)
            return [
                _log_frame(
                    ts,
                    f"Directive locked ✓ · {no} objectives, {nv} design variables, {nc} constraints",
                    level="ok",
                    phase="understand",
                    cycle=0,
                )
            ]
        return []

    if kind == "TECH_SPEC_PROGRESS":
        phase = str(line_obj.get("phase") or "")
        if phase == "start":
            return [_log_frame(ts, "Writing technology specification…", level="info", phase="finalize", cycle=cycle,
                               tag="tech_spec")]
        if phase == "ready":
            return [_log_frame(ts, "Technology specification ready", level="ok", phase="finalize", cycle=cycle,
                               tag="tech_spec")]
        if phase == "skipped":
            reason = sanitize_log_text(str(line_obj.get("reason") or ""), max_len=120)
            return [_log_frame(ts, "Technology specification skipped" + (f" ({reason})" if reason else ""),
                               level="warn", phase="finalize", cycle=cycle, tag="tech_spec")]
        return []

    if kind == "WEB_RECOVERED":
        promoted = int(line_obj.get("promoted") or 0)
        if promoted > 0:
            return [
                _log_frame(
                    ts,
                    f"Recovered {promoted} interrupted request(s) (charged at worst case)",
                    level="warn",
                    phase="diagnose",
                    cycle=cycle,
                )
            ]
        return []

    if kind == "WEB_ERROR":
        code = str(line_obj.get("code") or "RUN_ERROR")
        msg = sanitize_log_text(str(line_obj.get("message") or "Run failed"), max_len=600)
        retryable = bool(line_obj.get("retryable", False))
        return [
            ProjectedFrame(
                event_type="error",
                ts=ts,
                data={"code": code, "message": msg, "retryable": retryable, "phase": None},
            ),
        ]

    if kind == "WEB_RUN_ENDED":
        exit_kind = str(line_obj.get("exit") or "finished")
        verdict = line_obj.get("verdict")
        reason = sanitize_log_text(str(line_obj.get("reason") or ""),
                                   max_len=600 if exit_kind in ("rejected", "crashed") else 120)
        if exit_kind == "rejected":
            text = "Not started: the request could not be locked into a task — edit it and start again"
            lvl = "warn"
        elif exit_kind == "paused":
            text = f"Paused at cycle {cycle}"
            lvl = "info"
        elif line_obj.get("locked") is False:
            why = "Stopped" if "USER_STOP" in reason or not reason else reason[0].upper() + reason[1:] + "; stopped"
            text = f"{why} before the task was locked — nothing to resume; Start runs it again"
            lvl = "warn"
        elif exit_kind == "stopped" or "USER_STOP" in reason:
            text = "Stopped — checkpoint saved"
            lvl = "warn"
        elif verdict == "GOAL_ACHIEVED_CERTIFIED":
            text = "Goal achieved and certified ✓"
            lvl = "ok"
        elif verdict == "FRONTIER_EXHAUSTED_CERTIFIED":
            text = "Frontier exhausted: remaining targets proven physically unattainable ✓"
            lvl = "ok"
        elif verdict == "PARETO_CONVERGED_CERTIFIED":
            text = "Pareto front converged and certified ✓"
            lvl = "ok"
        elif verdict == "DEFINITIVE_INFEASIBILITY_CERTIFIED":
            text = "Directive proven infeasible ✓"
            lvl = "ok"
        elif verdict == "CONDITIONAL_INFEASIBILITY_CERTIFIED":
            text = "Infeasible only if the AI-assumed premises hold — see the listed assumptions"
            lvl = "warn"
        elif verdict == "BUDGET_EXHAUSTED_CHECKPOINTED":
            text = "Budget reached — checkpoint saved, you can resume"
            lvl = "warn"
        elif verdict == "STALLED_CIRCUIT_BREAKER":
            text = "No further progress — stopped"
            lvl = "warn"
        elif verdict == "FATAL_INTEGRITY_HALT":
            text = f"Integrity check failed — run halted ({reason})" if reason else "Integrity check failed — run halted"
            lvl = "error"
        elif verdict == "FATAL_TOOLCHAIN_HALT":
            text = f"Toolchain problem — run halted ({reason})" if reason else "Toolchain problem — run halted"
            lvl = "error"
        else:
            text = f"Run ended ({exit_kind})"
            lvl = "warn" if exit_kind != "finished" else "info"
        return [
            _log_frame(ts, text, level=lvl, phase="finalize", cycle=cycle),
            ProjectedFrame(
                event_type="run_terminal",
                ts=ts,
                data={
                    "status": exit_kind,
                    "verdict": verdict,
                    "reason": reason,
                    "cycles": int(line_obj.get("cycles") or cycle),
                    "spent_usd": float(line_obj.get("spent_usd") or 0.0),
                    "scope": ctx.scope,
                    "audit": line_obj.get("audit"),
                    "tech_spec": bool(line_obj.get("tech_spec")),
                    "next": list(line_obj.get("next") or []),
                },
            ),
        ]

    if kind == "STATE":
        state = str(line_obj.get("state") or "")
        phase = phase_for_state(state)
        frames: list[ProjectedFrame] = []
        # the INIT / DIAGNOSE_SIM_BOTTLENECK STATE event is persisted BEFORE the cycle counter advances, so its `cycle` is the
        # cycle that just closed (0 at the start): the line announces the NEXT cycle
        nxt = cycle + 1
        state_msgs = {
            "INIT": (f"Cycle {nxt} · diagnosing the biggest bottleneck", "info"),
            "DIAGNOSE_SIM_BOTTLENECK": (f"Cycle {nxt} · diagnosing the biggest bottleneck", "info"),
            "PROPOSE_HYPOTHESIS": (f"Cycle {cycle} · reasoning about a design change (Pro model)", "info"),
            "RUN_FALSUM": (f"Cycle {cycle} · verifying the idea (formal + numerical checks)", "info"),
            "UPDATE_REFUTATION_LEDGER": (f"Cycle {cycle} · recording what was learned", "info"),
            "PROPOSE_WIRING": (f"Cycle {cycle} · connecting the new component", "info"),
            "COMPILE_AND_OPTIMIZE_SIM": (f"Cycle {cycle} · compiling the simulator and optimizing (NSGA-II)", "info"),
            "EVALUATE_TERMINATION": (f"Cycle {cycle} · checking stopping conditions", "info"),
            "FINALIZE_DOSSIER": ("Writing the design dossier…", "info"),
            "RECONCILE_CONTRADICTION": ("Resolving a model inconsistency…", "info"),
        }
        if state in state_msgs:
            msg, lvl = state_msgs[state]
            log_cycle = nxt if state in ("INIT", "DIAGNOSE_SIM_BOTTLENECK") else cycle
            frames.append(_log_frame(ts, msg, level=lvl, phase=phase, cycle=log_cycle, tag=f"state:{state}:{cycle}"))
        elif state in TERMINAL_STATES:
            term_map = {
                "GOAL_ACHIEVED_CERTIFIED": ("Goal achieved and certified ✓", "ok"),
                "PARETO_CONVERGED_CERTIFIED": ("Pareto front converged and certified ✓", "ok"),
                "FRONTIER_EXHAUSTED_CERTIFIED": ("Frontier exhausted: remaining targets proven unattainable ✓", "ok"),
                "DEFINITIVE_INFEASIBILITY_CERTIFIED": ("Directive proven infeasible ✓", "ok"),
                "CONDITIONAL_INFEASIBILITY_CERTIFIED": ("Infeasible under AI-assumed premises (see assumptions)", "warn"),
                "BUDGET_EXHAUSTED_CHECKPOINTED": ("Budget reached — checkpoint saved, you can resume", "warn"),
                "STALLED_CIRCUIT_BREAKER": ("No further progress — stopped", "warn"),
                "FATAL_INTEGRITY_HALT": ("Integrity check failed — run halted", "error"),
                "FATAL_TOOLCHAIN_HALT": ("Toolchain problem — run halted", "error"),
            }
            msg, lvl = term_map.get(state, (f"Run reached {state}", "info"))
            frames.append(_log_frame(ts, msg, level=lvl, phase="finalize", cycle=cycle))
        frames.append(
            ProjectedFrame(
                event_type="cycle_update",
                ts=ts,
                data={
                    "cycle": cycle,
                    "phase_step": phase,
                    "state": state,
                    "closed": False,
                    "outcome": None,
                    "top_bottleneck": None,
                    "hypervolume": None,
                    "best": None,
                    "cost_usd": 0.0,
                    "tokens_in": 0,
                    "tokens_out": 0,
                    "wall_clock_s": 0.0,
                    "scope": ctx.scope,
                },
            )
        )
        return frames

    if kind == "CYCLE_BRIEF":
        tok = int(line_obj.get("tokens") or 0)
        return [_log_frame(ts, f"Cycle {cycle} · briefing prepared (~{tok} tokens)", level="info", phase="propose", cycle=cycle)]

    if kind == "REASONING_ARTIFACT":
        if cycle not in ctx.seen_reasoning_cycles:  # once per cycle, not once per run
            ctx.seen_reasoning_cycles.add(cycle)
            return [_log_frame(ts, "Reasoning saved for audit", level="info", phase="propose", cycle=cycle, tag="reasoning_saved")]
        return []

    if kind == "INIT_LOCK_TRANSLATION_RETRY":
        attempt = int(line_obj.get("attempt") or 2)
        return [_log_frame(ts, f"Reformatting model output (attempt {attempt})", level="warn", phase="understand", cycle=cycle)]

    if kind == "INIT_LOCK_REDRAFT":
        return [_log_frame(ts, "Revisiting the engineering plan before locking the directive", level="warn",
                           phase="understand", cycle=cycle)]

    if kind == "TRANSLATION":
        attempt = int(line_obj.get("attempt") or 1)
        if attempt > 1:
            return [_log_frame(ts, f"Reformatting model output (attempt {attempt})", level="warn", phase="propose", cycle=cycle)]
        return []

    if kind == "TRANSLATION_FAILED":
        # TRANSLATION_FAILED is emitted only after every translation attempt was spent, so it never means "retrying"
        subject = _TRANSLATION_SUBJECTS.get(str(line_obj.get("step") or ""), "the model output")
        reason = translation_failure_reason(line_obj.get("error"))
        step = str(line_obj.get("step") or "")
        tail = ("; nothing was verified this cycle"
                if step in ("PROPOSE_HYPOTHESIS", "PROJECT_TARGET_FORM") and not line_obj.get("mode_a_fallback") else "")
        return [_log_frame(ts, f"Cycle {cycle} · could not use {subject}: {reason}{tail}", level="warn",
                           phase="propose", cycle=cycle)]

    if kind == "PROPOSAL_BLOCKED":
        code = str(line_obj.get("code") or "")
        if "DUPLICATE" in code:
            msg = "Skipped a repeat idea"
        elif code == "INHERITED_REFUTATION":
            msg = "Skipped an idea refuted in the parent project"
        elif "REFUT" in code:
            msg = "Skipped an idea already refuted"
        else:
            msg = f"Skipped an idea ({code[:40]})" if code else "Skipped an idea"
        return [_log_frame(ts, msg, level="info", phase="propose", cycle=cycle)]

    if kind == "TARGET_FORM_PROJECTED":
        return [_log_frame(ts, "Verification target prepared", level="info", phase="verify", cycle=cycle)]

    if kind in ("TARGET_FORM_PREFLIGHT_REJECTED", "BOUND_FORM_PREFLIGHT_REJECTED"):
        # v1.6: "; retrying" is a promise of another attempt, so it is omitted on the rejection that ends the attempts
        # (attempt == max_attempts, an explicit `final`, or a bound form, which is composed once and never retried)
        try:
            attempt, max_attempts = int(line_obj.get("attempt") or 0), int(line_obj.get("max_attempts") or 0)
        except (TypeError, ValueError):
            attempt, max_attempts = 0, 0
        final = (kind == "BOUND_FORM_PREFLIGHT_REJECTED" or bool(line_obj.get("final"))
                 or (max_attempts > 0 and attempt >= max_attempts))
        raw_code = str(line_obj.get("code") or line_obj.get("diagnosis") or "").strip()
        code_tag = f": {raw_code[:48]}" if raw_code and re.fullmatch(r"[A-Z0-9_]+", raw_code) else ""
        reason = _fidelity_reason(line_obj.get("error"))
        if reason:   # the reason already names the verifier code
            code_tag = f": {reason}"
        return [
            _log_frame(
                ts,
                f"Verification target rejected locally (no cost{code_tag})" + ("" if final else "; retrying"),
                level="warn",
                phase="verify",
                cycle=cycle,
            )
        ]

    if kind == "MODE_B_FALLBACK_MODE_A":
        return [_log_frame(ts, "Switching verification strategy", level="info", phase="verify", cycle=cycle)]

    if kind == "MODE_A_FALLBACK_SKIPPED":
        why = {"DUPLICATE_BRIEF": "that claim was already tried that way", "MAX_ATTEMPTS": "it was already tried several times",
               "CYCLE_HEADROOM": "this cycle has no budget left for it",
               "COOLDOWN": "the prose route is cooling down after reaching its token cap"}.get(
                   str(line_obj.get("reason") or ""), "a guard refused it")
        return [_log_frame(ts, f"Skipped the prose verification fallback: {why}", level="info", phase="verify", cycle=cycle)]

    if kind == "TARGET_FORM_REPAIR_STOPPED":
        why = ("this cycle has no budget left for another attempt" if line_obj.get("reserve_tokens") == 0
               else "the cycle must keep budget for the fallback")
        return [_log_frame(ts, f"Stopped repairing the verification target: {why}", level="info", phase="verify",
                           cycle=cycle)]

    if kind == "WIRING_AMBIGUOUS":
        unres = line_obj.get("unresolved")
        n = len(unres) if isinstance(unres, list) else int(unres or 1)
        return [
            _log_frame(
                ts,
                f"Some connections are ambiguous ({n}); asking for a clearer wiring",
                level="warn",
                phase="integrate",
                cycle=cycle,
            )
        ]

    if kind == "CONSISTENCY_AUDIT":
        l1 = bool(line_obj.get("l1_passed"))
        l3 = bool(line_obj.get("l3_passed"))
        l4 = bool(line_obj.get("l4_passed"))
        if l1 and l3 and l4:
            err = line_obj.get("diff_parity_max_rel_err")
            err_s = f" (parity error {float(err):.1e})" if isinstance(err, (int, float)) else ""
            return [
                _log_frame(
                    ts,
                    f"Cycle {cycle} · integration checks passed ✓{err_s}",
                    level="ok",
                    phase="integrate",
                    cycle=cycle,
                )
            ]
        friendly = _friendly_code(line_obj.get("error_code"))
        return [
            _log_frame(
                ts,
                f"Integration check failed: {friendly}",
                level="warn",
                phase="integrate",
                cycle=cycle,
            )
        ]

    if kind == "RECONCILIATION":
        resolved = line_obj.get("resolved")
        if resolved is True:
            return [_log_frame(ts, "Model inconsistency resolved", level="info", phase="integrate", cycle=cycle)]
        if resolved is False:
            return [_log_frame(ts, "Model inconsistency could not be resolved", level="warn", phase="integrate", cycle=cycle)]
        return [_log_frame(ts, "Model inconsistency checked", level="info", phase="integrate", cycle=cycle)]

    if kind == "FEASIBILITY_ASSESSMENT":
        conf = line_obj.get("conflicting_constraint_ids")
        n = len(conf) if isinstance(conf, list) else 0
        return [
            _log_frame(
                ts,
                f"Testing whether the directive is infeasible ({n} constraints in conflict)",
                level="info",
                phase="diagnose",
                cycle=cycle,
            )
        ]

    if kind == "INFEASIBILITY_CERTIFICATE":
        dig = str(line_obj.get("digest") or "")[:12]
        return [
            _log_frame(
                ts,
                f"Infeasibility certified ✓ · certificate {dig}" if dig else "Infeasibility certified ✓",
                level="ok",
                phase="evaluate",
                cycle=cycle,
            )
        ]

    if kind == "LOOP_DETECTED":
        return [_log_frame(ts, f"Cycle {cycle} · repeated issue detected", level="warn", phase="evaluate", cycle=cycle,
                           tag=f"loop:{cycle}")]

    if kind == "RECOVERY_DIRECTIVE_APPLIED":
        pivot = str(line_obj.get("pivot") or "")
        msg = {"ROTATE": f"Cycle {cycle} · switching to another open bottleneck to unblock progress",
               "COOLDOWN_INFEASIBILITY": f"Cycle {cycle} · no conflict found; switching to constructive modelling",
               "HALT": f"Cycle {cycle} · recovery options exhausted"}.get(
            pivot, f"Cycle {cycle} · switching approach to resolve a repeated issue")
        return [_log_frame(ts, msg, level="warn" if pivot == "HALT" else "info", phase="evaluate", cycle=cycle,
                           tag=f"recovery:{cycle}")]

    if kind == "AUTO_FRONTIER_ESCALATION":
        return [_log_frame(ts, "Escalating to the frontier physics profile", level="warn", phase="evaluate", cycle=cycle)]

    if kind == "CERTIFIED_COVERAGE" and not line_obj.get("error"):
        try:
            frac = float(line_obj.get("box_fraction"))
            feas = float(line_obj.get("feasible_fraction"))
        except (TypeError, ValueError):
            return []
        ok = bool(line_obj.get("ok"))
        msg = (f"Certified coverage (sampled): {frac * 100:.1f}% of the design box, {feas * 100:.1f}% of its feasible designs"
               + ("" if ok else "; extending the validity domain"))
        return [_log_frame(ts, msg, level="info" if ok else "warn", phase="evaluate", cycle=cycle)]

    # Unknown diagnostic kinds are dropped (whitelist, never echoed).
    return []
