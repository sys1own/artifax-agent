"""Stage 2 + repair through the minimal-core path (`nl/frontend_core.py`, layer 3).

`IntentCore` draws -> deterministic assembly -> compile-in-the-loop sampling -> typed transactional repair.
`run_frontend` delegates here by default; `HYPO_NL_STAGE2=legacy` selects the previous `invar.intent.v1` projection,
which is kept as the fallback.
"""
from __future__ import annotations

import os
from typing import Any

from hypo_verify.ir.evidence import InconclusiveReasonCode
from hypo_verify.nl.contracts import DiagnosticItem
from hypo_verify.nl.core_schema import IntentCore
from hypo_verify.nl.contracts import to_portable_wire_schema
from hypo_verify.nl.frontend import (
    FrontendResult,
    NLCaller,
    ProgressCallback,
    _brief_diagnostic,
    _build_block_b,
    _claim_snapshot,
    _classify_unresolved_reason,
    _emit,
    _invoke,
    load_prompt_text,
    may_clarify,
    with_capability_contract,
)
from hypo_verify.nl.planlint import lint_plan, render_findings
from hypo_verify.nl.repair import compute_diagnostic_fingerprint
from hypo_verify.nl.repair2 import Repair2Result, repair_blueprint, severity
from hypo_verify.nl.sample import (
    Candidate,
    SamplerConfig,
    SampleOutcome,
    clip_words,
    evaluate_payload,
    sample_stage2,
    structured_error_digest,
)
from hypo_verify.nl.target_schemas import classify_target, form_wire_schema, render_stage2_prompt

def stage2_mode() -> str:
    raw = (os.environ.get("HYPO_NL_STAGE2") or "").strip().lower()
    return "legacy" if raw == "legacy" else "core"


def target_forms_enabled() -> bool:
    """Target-conditioned Stage 2 forms (on by default on the core path; `HYPO_NL_TARGET_FORMS=0` restores the full contract)."""
    return (os.environ.get("HYPO_NL_TARGET_FORMS") or "").strip().lower() not in ("0", "false", "off", "no")


def sampler_config_from_env() -> SamplerConfig:
    def _int(name: str, default: int, lo: int, hi: int) -> int:
        raw = (os.environ.get(name) or "").strip()
        return max(lo, min(hi, int(raw))) if raw.isdigit() else default

    return SamplerConfig(n_max=_int("HYPO_NL_SAMPLE_N", 3, 1, 8), first_wave=_int("HYPO_NL_SAMPLE_FIRST", 1, 1, 8),
                         wave_size=_int("HYPO_NL_SAMPLE_WAVE", 2, 1, 8))


def _telemetry(outcome: SampleOutcome | None, rep: Repair2Result | None, *, stage1_tokens: tuple[int, int],
               reask: bool, plan: tuple[Any, ...] = ()) -> dict[str, Any]:
    t: dict[str, Any] = {
        "stage2_mode": "core",
        "stage1_input_tokens": stage1_tokens[0], "stage1_output_tokens": stage1_tokens[1],
        "stage2_reask": reask, "plan_findings": [f.code for f in plan],
    }
    if outcome is not None:
        t.update({"draws": len(outcome.candidates), "waves": outcome.waves, "early_exit": outcome.early_exit,
                  "stage2_input_tokens": outcome.input_tokens, "stage2_output_tokens": outcome.output_tokens,
                  "clean_draws": sum(1 for c in outcome.candidates if c.clean)})
    if rep is not None:
        t.update({"repair_llm_calls": rep.llm_calls, "repair_input_tokens": rep.input_tokens,
                  "repair_output_tokens": rep.output_tokens, "repair_attempts": [a.to_dict() for a in rep.attempts],
                  "tier0_accepted": sum(1 for a in rep.attempts if a.tier == 0 and a.outcome == "accepted")})
    t["input_tokens"] = sum(int(t.get(k, 0)) for k in ("stage1_input_tokens", "stage2_input_tokens", "repair_input_tokens"))
    t["output_tokens"] = sum(int(t.get(k, 0)) for k in ("stage1_output_tokens", "stage2_output_tokens", "repair_output_tokens"))
    return t


def _attempt_log(rep: Repair2Result | None, final_pass: str, diags: tuple[DiagnosticItem, ...], halt: str) -> tuple[dict[str, Any], ...]:
    """One entry per repair attempt plus the final compile; the final entry carries the claims and quotes Stage 2 chose (diagnostics only)."""
    log: list[dict[str, Any]] = []
    for i, a in enumerate(rep.attempts if rep else (), 1):
        seen = tuple(getattr(a, "diagnostics", ()) or ())
        log.append({"attempt": i, "pass": f"repair2-tier{a.tier}",
                    "fingerprint": compute_diagnostic_fingerprint(seen) if seen else "", "allowed_targets": [],
                    "diagnostics": [_brief_diagnostic(d) for d in seen], "outcome": f"{a.description} -> {a.outcome}"})
    log.append({"attempt": len(log) + 1, "pass": final_pass or "compile", "fingerprint": "", "allowed_targets": [],
                "diagnostics": [_brief_diagnostic(d) for d in diags], "outcome": f"halted: {halt}" if halt else "",
                "claims": _claim_snapshot(rep.blueprint) if rep is not None else []})
    return tuple(log)


async def run_core_stage2(
    *,
    prompt_nfc: str,
    derivation: str,
    llm_caller: NLCaller,
    locked_symbols: frozenset[str],
    locked_equation_ids: frozenset[str],
    progress_cb: ProgressCallback | None,
    stage1_tokens: tuple[int, int] = (0, 0),
    matched_target_id: str | None = None,
    caller_target: str | None = None,
    suggested_target: str | None = None,
) -> FrontendResult:
    mode = "research"
    plan_findings = lint_plan(prompt_nfc, derivation)
    s2_user = _build_block_b(prompt=prompt_nfc, evidence_bundle="", derivation=derivation) + render_findings(plan_findings)
    cfg = sampler_config_from_env()

    def contract(target: str | None) -> tuple[list[dict[str, str]], dict[str, Any], str]:
        """(messages, wire schema, schema name): one target's form, or the full `IntentCore` when no target is clear."""
        if target is None:
            system = with_capability_contract(load_prompt_text("stage2_core.txt"), matched_target_id)
            schema, name = to_portable_wire_schema(IntentCore), "invar.intent_core.v2"
        else:
            system, schema = render_stage2_prompt(target), form_wire_schema(target)
            name = schema["properties"]["schema_version"]["enum"][0]
        return [{"role": "system", "content": system}, {"role": "user", "content": s2_user}], schema, name

    async def sample(target: str | None) -> SampleOutcome:
        msgs, schema, _ = contract(target)

        async def draw(i: int):
            stage = "nl_stage2_core" if i == 0 else "nl_stage2_core_sample"
            _emit(progress_cb, "nl_stage2_dispatch", {"stage": stage, "draw": i, "target_form": target or ""})
            return await _invoke(llm_caller, stage, list(msgs), schema)

        return await sample_stage2(draw, prompt=prompt_nfc, config=cfg, locked_symbols=locked_symbols,
                                   progress_cb=lambda e, p: _emit(progress_cb, e, p))

    target = classify_target(prompt_nfc, caller_target, suggested=suggested_target) if target_forms_enabled() else None
    outcome = await sample(target)
    if target is not None and outcome.chosen is None and any(c.outside_form for c in outcome.candidates):
        _emit(progress_cb, "nl_target_form_fallback", {"target_form": target})
        first = outcome
        target = None
        outcome = await sample(target)
        outcome = SampleOutcome(first.candidates + outcome.candidates, outcome.chosen, outcome.best_failed or first.best_failed,
                                first.waves + outcome.waves, first.input_tokens + outcome.input_tokens,
                                first.output_tokens + outcome.output_tokens, outcome.early_exit, outcome.refusal)
    base_msgs, wire_schema, schema_name = contract(target)
    recovery = tuple(s for c in outcome.candidates for s in c.recovery_steps)
    tier_used = next((c.tier_used for c in outcome.candidates if c.tier_used), "")
    common = dict(mode=mode, stage1_markdown=derivation, tier_used=tier_used, recovery_steps=recovery)

    if outcome.refusal is not None:
        return FrontendResult(ok=True, early_verdict="REFUSED_UNSUITABLE", refusal_reason=outcome.refusal.refused,
                              telemetry=_telemetry(outcome, None, stage1_tokens=stage1_tokens, plan=plan_findings, reask=False), **common)

    ch = outcome.chosen
    reask = False
    if ch is None and outcome.best_failed is None:
        # nothing reached the compiler: one schema re-ask carrying the first error (mirrors the legacy path)
        reask = True
        err = structured_error_digest(outcome.candidates)
        msgs = list(base_msgs) + [{"role": "user", "content": f"Your previous JSON failed validation:\n{err}\n"
                                                              f"Output a single valid {schema_name} json object."}]
        res = await _invoke(llm_caller, "nl_stage2_core_reask", msgs, wire_schema)
        if getattr(res, "refused", False):
            return FrontendResult(ok=True, early_verdict="REFUSED_UNSUITABLE",
                                  refusal_reason=res.refusal_reason or "Provider refused request",
                                  telemetry=_telemetry(outcome, None, stage1_tokens=stage1_tokens, plan=plan_findings, reask=True), **common)
        if getattr(res, "ok", False) and getattr(res, "parsed", None) is not None:
            ev = evaluate_payload(len(outcome.candidates), "nl_stage2_core_reask", res.parsed, prompt=prompt_nfc,
                                  locked_symbols=locked_symbols)
            if ev.clean or (ev.compile is not None and ev.compile.ok):
                ch = ev
            elif ev.compile is not None:
                outcome = SampleOutcome(outcome.candidates + (ev,), None, ev, outcome.waves, outcome.input_tokens,
                                        outcome.output_tokens, False)
            else:
                err = structured_error_digest((ev,))
        else:
            err = res.error or err
        if ch is None and outcome.best_failed is None:
            _emit(progress_cb, "nl_unresolved", {"reason": InconclusiveReasonCode.NL_SCHEMA_UNRECOVERABLE.value})
            return FrontendResult(
                ok=False, reason_code=InconclusiveReasonCode.NL_SCHEMA_UNRECOVERABLE,
                diagnostics=(DiagnosticItem(error_code="E_SCHEMA", offending_collection="root", offending_id="root",
                                            math_explanation=f"Stage 2 core validation failed after re-ask: {err}",
                                            valid_options=[]),),
                attempt_log=({"attempt": 0, "pass": "stage2_schema", "fingerprint": "", "allowed_targets": [],
                              "diagnostics": [{"code": "E_SCHEMA", "collection": "root", "id": "root",
                                               "message": clip_words(err, 600)}],
                              "outcome": "halted: Stage 2 output never validated against invar.intent_core.v2"},),
                halt_reason="stage 2 core validation failed after re-ask",
                telemetry=_telemetry(outcome, None, stage1_tokens=stage1_tokens, plan=plan_findings, reask=True), **common)

    if ch is not None and ch.compile is not None and ch.compile.ok:
        cres = ch.compile
        notes = tuple(ch.assembly.notes) if ch.assembly else ()
        if cres.early_verdict is not None:
            bp = cres.blueprint
            return FrontendResult(
                ok=True, compile_result=cres, early_verdict=cres.early_verdict,
                refusal_reason=bp.problem_summary if bp and cres.early_verdict.startswith("REFUSED") else "",
                clarification_questions=cres.clarification_questions, advisories=cres.advisories + notes,
                telemetry=_telemetry(outcome, None, stage1_tokens=stage1_tokens, plan=plan_findings, reask=reask), **common)
        _emit(progress_cb, "nl_sealed", {"blueprint_digest": cres.blueprint_digest, "repairs": 0})
        return FrontendResult(ok=True, compile_result=cres, compile_repair_count=0, advisories=cres.advisories + notes,
                              telemetry=_telemetry(outcome, None, stage1_tokens=stage1_tokens, plan=plan_findings, reask=reask), **common)

    # ---- no clean draw: typed transactional repair on the least-severe failed draw ----
    failed: Candidate = outcome.best_failed  # type: ignore[assignment]
    assert failed.compile is not None and failed.blueprint is not None
    rep = await repair_blueprint(
        failed.blueprint, failed.compile, prompt=prompt_nfc, llm_call=llm_caller, load_prompt=load_prompt_text,
        locked_symbols=locked_symbols, locked_equation_ids=locked_equation_ids,
        progress_cb=lambda e, p: _emit(progress_cb, e, p))
    recovery = recovery + rep.recovery_steps
    common["recovery_steps"] = recovery
    tele = _telemetry(outcome, rep, stage1_tokens=stage1_tokens, reask=reask, plan=plan_findings)
    cres = rep.compile_result
    notes = tuple(failed.assembly.notes) if failed.assembly else ()

    if cres.ok and cres.early_verdict is None:
        _emit(progress_cb, "nl_sealed", {"blueprint_digest": cres.blueprint_digest, "repairs": rep.llm_calls})
        return FrontendResult(ok=True, compile_result=cres, compile_repair_count=rep.llm_calls,
                              advisories=cres.advisories + notes,
                              attempt_log=_attempt_log(rep, "", (), ""), telemetry=tele, **common)
    if cres.ok:  # the repaired model compiled into an early verdict
        return FrontendResult(ok=True, compile_result=cres, compile_repair_count=rep.llm_calls,
                              early_verdict=cres.early_verdict, clarification_questions=cres.clarification_questions,
                              advisories=cres.advisories + notes, attempt_log=_attempt_log(rep, "", (), ""),
                              telemetry=tele, **common)

    asked = rep.clarification or tuple((rep.blueprint.clarification_needed or ())[:3])
    # the draft's own question needs a blocking diagnostic the user can answer; a repair's question needs no other kind
    if may_clarify(cres.diagnostics, asked) and (cres.diagnostics or rep.clarification):
        return FrontendResult(ok=True, compile_result=cres, compile_repair_count=rep.llm_calls,
                              early_verdict="NEEDS_CLARIFICATION", clarification_questions=tuple(asked[:3]),
                              diagnostics=cres.diagnostics, advisories=cres.advisories + notes,
                              attempt_log=_attempt_log(rep, cres.failed_pass, cres.diagnostics, rep.halt_reason),
                              halt_reason=rep.halt_reason, telemetry=tele, **common)
    reason = _classify_unresolved_reason(cres.diagnostics)
    log = _attempt_log(rep, cres.failed_pass, cres.diagnostics, rep.halt_reason)
    _emit(progress_cb, "nl_unresolved", {"reason": reason.value, "repairs": rep.llm_calls, "halt_reason": rep.halt_reason,
                                         "severity": list(severity(cres))})
    return FrontendResult(ok=False, compile_result=cres, compile_repair_count=rep.llm_calls, reason_code=reason,
                          diagnostics=cres.diagnostics, advisories=cres.advisories + notes, attempt_log=log,
                          halt_reason=rep.halt_reason, telemetry=tele, **common)
