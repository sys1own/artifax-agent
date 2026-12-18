"""Stage 1 / Stage 2 / Line 3 Repair Orchestrator (`hypo_verify/nl/frontend.py`, layer 3).

Callables are injected by the caller (`research/nl_plan.py`).
Never imports `research`, `server`, or `runtime`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import importlib.resources
import re
import inspect
import unicodedata
from typing import Any, Awaitable, Callable, Literal

from pydantic import ValidationError

from hypo_verify.ir.evidence import InconclusiveReasonCode
from hypo_verify.ir.json_recovery import recover_json_sap
from hypo_verify.llm.structured import StructuredResult
from hypo_verify.nl import CompileResult, compile_blueprint
from hypo_verify.nl.contracts import (
    BlueprintPatch,
    DiagnosticItem,
    IntentBlueprint,
    blueprint_from_wire,
    to_portable_wire_schema,
)
from hypo_verify.nl.fidelity import compute_claim_lock
from hypo_verify.nl.normalize import pre_normalize_raw_blueprint
from hypo_verify.nl.repair import (
    MAX_REPAIRS,
    FingerprintBreaker,
    apply_blueprint_patch,
    build_diagnostic_slice,
)

NLCaller = Callable[
    [str, list[dict[str, str]], dict[str, Any] | None],
    StructuredResult | Awaitable[StructuredResult],
]
ProgressCallback = Callable[[str, dict[str, Any]], None]


def with_capability_contract(system_prompt: str, matched_target_id: str | None = None) -> str:
    """Append the generated capability block (allowed functions, functional ops, target inputs) to a system prompt."""
    from hypo_verify.config import mc_statistical_certification
    from hypo_verify.ir.capabilities import render_manifest_for_prompt
    from hypo_verify.nl.frontend_core import stage2_mode

    block = render_manifest_for_prompt("compiler", matched_target_id, stage2_mode(),
                                       statistical_certification=mc_statistical_certification())
    return f"{system_prompt.rstrip()}\n\n{block}\n"


_STAGE1_CLASS_RE = re.compile(r"(?im)^[\s>*_-]*unsupported\s+class\s*:?\**\s*`?([A-Z][A-Z_]+)`?")
_STAGE1_TARGET_RE = re.compile(r"(?im)^[\s>*_-]*matched\s+target\s*:?\**\s*`?([A-Z][A-Z_]+)`?")
_STAGE1_REFUSED_RE = re.compile(r"(?im)^\W*(?:feasibility\W+)?(?:verdict\W*)?(REFUSED_(?:UNSUITABLE|IMPOSSIBLE))\b|\b(REFUSED_(?:UNSUITABLE|IMPOSSIBLE))\b")
# A surrogate verdict that names an unsupported class still changes the question being tested: stop and suggest it instead.
_STAGE1_SURROGATE_RE = re.compile(r"(?im)^\W*(?:feasibility\W+)?(?:verdict\W*)?REFORMULATED_SURROGATE\b")


def _parse_stage1_capability(markdown: str) -> tuple[str | None, str | None, str | None]:
    """``(refusal_verdict, unsupported_class, matched_target_id)`` read from Stage 1 section 6; ids are validated against the manifest.

    A refusal verdict is returned only together with a manifest-valid unsupported class: free-text refusals stay with Stage 2.
    """
    from hypo_verify.ir.capabilities import get_manifest

    manifest = get_manifest()
    section = markdown.split("## 6.", 1)[1] if "## 6." in markdown else markdown[-1500:]
    cls = _STAGE1_CLASS_RE.search(section)
    cls_id = cls.group(1) if cls and cls.group(1) in manifest.unsupported_ids else None
    tgt = _STAGE1_TARGET_RE.search(section)
    tgt_id = tgt.group(1) if tgt and tgt.group(1) in manifest.known_target_ids else None
    refused = _STAGE1_REFUSED_RE.search(section)
    verdict = (refused.group(1) or refused.group(2)) if refused else None
    if verdict is None and cls_id and _STAGE1_SURROGATE_RE.search(section):
        verdict = "REFUSED_UNSUITABLE"
    return (verdict if (verdict and cls_id) else None, cls_id, tgt_id)


def _stage1_justification(markdown: str, limit: int = 400) -> str:
    """The model's own one-sentence reason from section 6 (verdict line onward), whitespace-collapsed and word-clipped."""
    section = markdown.split("## 6.", 1)[1] if "## 6." in markdown else ""
    text = " ".join(re.split(r"(?im)^\W*matched target:", section)[0].split())
    text = re.sub(r"^\W*Feasibility\W*", "", text)
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + " \u2026"


def load_prompt_text(filename: str) -> str:
    """Load a verbatim Block A prompt file via `importlib.resources`."""
    return (
        importlib.resources.files("hypo_verify.nl.prompts")
        .joinpath(filename)
        .read_text(encoding="utf-8")
    )


def sap_recover_for_structured(raw: str, schema: dict[str, Any] | None) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Adapter passed into `llm.structured.call_structured_llm` so `llm` never imports `ir`."""
    res = recover_json_sap(raw, schema=schema)
    return res.data, res.recovery_steps


def _build_block_b(
    *,
    prompt: str,
    evidence_bundle: str = "",
    derivation: str = "",
    diagnostic_slice_json: str = "",
) -> str:
    """Fixed-order Block B user message (Section 6.3). Omit empty sections."""
    sections: list[str] = [f"ORIGINAL USER PROMPT\n{unicodedata.normalize('NFC', prompt)}"]
    if evidence_bundle.strip():
        sections.append(f"EVIDENCE BUNDLE\n{evidence_bundle.strip()}")
    if derivation.strip():
        sections.append(f"DERIVATION\n{derivation.strip()}")
    if diagnostic_slice_json.strip():
        sections.append(f"DIAGNOSTIC SLICE\n{diagnostic_slice_json.strip()}")
    return "\n\n".join(sections)


async def _invoke(
    caller: NLCaller,
    stage: str,
    messages: list[dict[str, str]],
    schema: dict[str, Any] | None,
) -> StructuredResult:
    res = caller(stage, messages, schema)
    if inspect.isawaitable(res):
        res = await res
    return res


def _emit(cb: ProgressCallback | None, event: str, payload: dict[str, Any]) -> None:
    if cb is not None:
        try:
            cb(event, payload)
        except Exception:
            pass


# An answerable prompt may only end in NEEDS_CLARIFICATION when what is missing is something the USER must supply.
_CLARIFIABLE = frozenset({"E_UNDERDETERMINED_SYSTEM", "E_DOMAIN_UNBOUND", "E_UNGROUNDED_CLAIM", "E_TEMPORAL_SCOPE_UNBOUND"})


def may_clarify(diagnostics: Any, questions: Any) -> bool:
    """True when ``questions`` may be put to the user: there is something to ask, and no blocking diagnostic is a compile
    failure the user cannot fix. A repair model that gives up does not make an answerable prompt underdetermined."""
    return bool(questions) and {d.error_code for d in diagnostics} <= _CLARIFIABLE

@dataclass(frozen=True)
class FrontendResult:
    ok: bool
    mode: Literal["research"]
    compile_result: CompileResult | None = None
    compile_repair_count: int = 0
    reason_code: InconclusiveReasonCode = InconclusiveReasonCode.NONE
    early_verdict: str | None = None
    refusal_reason: str = ""
    clarification_questions: tuple[str, ...] = ()
    diagnostics: tuple[DiagnosticItem, ...] = ()
    advisories: tuple[str, ...] = ()
    claim_drift_log: tuple[dict[str, str], ...] = ()
    stage1_markdown: str = ""
    tier_used: str = ""
    recovery_steps: tuple[str, ...] = ()
    # One entry per deterministic compile attempt: pass, diagnostics, fingerprint, repair outcome (see `_record_attempt`).
    attempt_log: tuple[dict[str, Any], ...] = ()
    halt_reason: str = ""
    # Capability contract (ir.capabilities): set when Stage 1 judged the request against the manifest.
    matched_target_id: str | None = None
    unsupported_class: str | None = None
    # Token / draw / repair accounting for the audit harness (empty on the legacy path).
    telemetry: dict[str, Any] = field(default_factory=dict)

    def failure_summary(self) -> str:
        """Single-line, human-readable account of why the front end did not seal (empty when it did)."""
        return _summarize_attempt_log(self.attempt_log, halt_reason=self.halt_reason, diagnostics=self.diagnostics)

    def to_report_dict(self) -> dict[str, Any]:
        cr = self.compile_result
        return {
            "ok": self.ok,
            "mode": self.mode,
            "compile_repair_count": self.compile_repair_count,
            "reason_code": self.reason_code.value,
            "early_verdict": self.early_verdict,
            "refusal_reason": self.refusal_reason,
            "clarification_questions": list(self.clarification_questions),
            "diagnostics": [d.model_dump(mode="json") for d in self.diagnostics],
            "advisories": list(self.advisories),
            "claim_drift_log": list(self.claim_drift_log),
            "claim_lock": cr.claim_lock if cr else "",
            "blueprint_digest": cr.blueprint_digest if cr else "",
            "tier_used": self.tier_used,
            "recovery_steps": list(self.recovery_steps),
            "attempt_log": [dict(a) for a in self.attempt_log],
            "halt_reason": self.halt_reason,
            "matched_target_id": self.matched_target_id,
            "unsupported_class": self.unsupported_class,
            "telemetry": dict(self.telemetry),
        }


_MESSAGE_LIMIT = 600


def _add_outcome(entry: dict[str, Any], text: str) -> None:
    """Append to an attempt's outcome (a carried attempt may see several repairs; none may erase another)."""
    entry["outcome"] = f"{entry['outcome']}; {text}" if entry.get("outcome") else text


def _brief_diagnostic(d: DiagnosticItem) -> dict[str, Any]:
    msg = " ".join(str(d.math_explanation or "").split())
    if len(msg) > _MESSAGE_LIMIT:
        msg = msg[: _MESSAGE_LIMIT - 1] + "\u2026"
    return {"code": d.error_code, "collection": d.offending_collection, "id": d.offending_id, "message": msg}


_INDEXED_FORM_RE = re.compile(r"(?i)\\sum|\\prod|\bsum_?\{|\bprod_?\{|[\u03a3\u2211\u220f]|\bbinom(?:ial)?\s*\(|\bfactorial\s*\(|\bchoose\s*\(")


def _claim_snapshot(blueprint: Any) -> list[dict[str, str]]:
    """The claims Stage 2 produced, with the quote each one chose (bounded). Diagnostics only: nothing reads this for a verdict.

    A claim that "cannot be bound to its quote" is undiagnosable without the quote the model actually wrote.
    """
    try:
        return [{"id": str(c.id)[:60], "role": str(c.role), "predicate": str(c.predicate_expr)[:200], "unit": str(c.unit)[:40],
                 "source_quote": str(c.source_quote)[:300]} for c in list(getattr(blueprint, "intent_items", ()) or ())[:12]]
    except Exception:  # noqa: BLE001 - a diagnostics aid must never break a compile
        return []


def _capability_hint(attempt_log: Any, diagnostics: Any) -> str:
    """Name the unsupported class when the compile errors show an expression form the grammar cannot express."""
    texts = [str(d.get("message") or "") for e in attempt_log or () for d in (e.get("diagnostics") or ())]
    texts += [str(getattr(d, "math_explanation", "") or "") for d in diagnostics or ()]
    if not any(_INDEXED_FORM_RE.search(t) for t in texts):
        return ""
    from hypo_verify.ir.capabilities import get_manifest

    spec = next(u for u in get_manifest().unsupported if u.class_id == "INDEXED_SUMS_OR_COMBINATORICS")
    return f"unsupported class {spec.class_id}: {spec.refusal_guidance}"


def _summarize_attempt_log(
    attempt_log: tuple[dict[str, Any], ...] | list[dict[str, Any]],
    *,
    halt_reason: str = "",
    diagnostics: tuple[DiagnosticItem, ...] = (),
    per_attempt: int = 3,
) -> str:
    """``attempt 1 [structure]: E_UNIT_INCOHERENT@equations:eq2 -> attempt 2 [...]: ...`` plus the halt reason.

    The concrete error code, compile pass and offending ``collection:id`` of every attempt are always present, so a
    failed run can be diagnosed from its terminal message alone.
    """
    parts: list[str] = []
    for entry in attempt_log or ():
        diags = entry.get("diagnostics") or []
        shown = ", ".join(f"{d.get('code')}@{d.get('collection')}:{d.get('id')}" for d in diags[:per_attempt])
        if len(diags) > per_attempt:
            shown += f", +{len(diags) - per_attempt} more"
        outcome = str(entry.get("outcome") or "")
        parts.append(f"attempt {entry.get('attempt')} [{entry.get('pass') or '?'}]: {shown or 'no diagnostics'}"
                     + (f" ({outcome})" if outcome else ""))
    if not parts and diagnostics:
        shown = ", ".join(f"{d.error_code}@{d.offending_collection}:{d.offending_id}" for d in diagnostics[:per_attempt])
        parts.append(f"attempt 1: {shown}")
    text = " -> ".join(parts)
    if attempt_log:
        last = (attempt_log[-1].get("diagnostics") or [{}])[0]
        if last.get("message"):
            text += f" | first diagnostic: {last['message']}"
    hint = _capability_hint(attempt_log, diagnostics)
    if hint:
        text += f" | {hint}"
    if halt_reason:
        text += f" | halted: {halt_reason}"
    return text


def _classify_unresolved_reason(diagnostics: tuple[DiagnosticItem, ...]) -> InconclusiveReasonCode:
    codes = {d.error_code for d in diagnostics}
    if "E_UNSUPPORTED_ARCHETYPE" in codes or "E_UNSUPPORTED_FUNCTIONAL" in codes:
        return InconclusiveReasonCode.NL_UNSUPPORTED_ARCHETYPE
    if "E_UNGROUNDED_CLAIM" in codes:
        return InconclusiveReasonCode.NL_UNGROUNDED_CLAIM
    if "E_SCHEMA" in codes:
        return InconclusiveReasonCode.NL_SCHEMA_UNRECOVERABLE
    return InconclusiveReasonCode.NL_FRONTEND_UNRESOLVED


async def run_frontend(
    prompt: str,
    *,
    mode: Literal["research"],
    llm_caller: NLCaller,
    evidence_bundle: str = "",
    literature: str = "",
    locked_symbols: frozenset[str] = frozenset(),
    locked_equation_ids: frozenset[str] = frozenset(),
    skip_stage1: bool = False,
    progress_cb: ProgressCallback | None = None,
    matched_target_id: str | None = None,
    allow_capability_refusal: bool = True,
) -> FrontendResult:
    """Execute Stage 1 (free Markdown) -> Stage 2 (invar.intent.v1) -> deterministic compile -> Line 3 repair."""
    prompt_nfc = unicodedata.normalize("NFC", prompt or "")
    derivation = ""
    tier_used = ""
    recovery_steps: list[str] = []
    stage1_tokens = (0, 0)
    caller_target, suggested_target = matched_target_id, None

    # ---- Stage 1: Free-form scientific / architecture derivation ----
    if not skip_stage1:
        _emit(progress_cb, "nl_stage1_dispatch", {"mode": mode})
        s1_sys = with_capability_contract(load_prompt_text("stage1_research.txt"), matched_target_id)
        s1_ev = "\n\n".join(p for p in (evidence_bundle.strip(), literature.strip()) if p)
        s1_user = _build_block_b(prompt=prompt_nfc, evidence_bundle=s1_ev)
        s1_res = await _invoke(
            llm_caller,
            "nl_stage1",
            [{"role": "system", "content": s1_sys}, {"role": "user", "content": s1_user}],
            None,
        )
        _emit(progress_cb, "nl_stage1_done", {"ok": s1_res.ok, "refused": s1_res.refused})
        if s1_res.refused:
            return FrontendResult(
                ok=True,
                mode=mode,
                early_verdict="REFUSED_UNSUITABLE",
                refusal_reason=s1_res.refusal_reason or "Provider refused request",
                tier_used=s1_res.tier_used,
            )
        stage1_tokens = (int(getattr(s1_res, "input_tokens", 0) or 0), int(getattr(s1_res, "output_tokens", 0) or 0))
        if s1_res.ok:
            derivation = s1_res.raw_text
            refusal, unsupported, stage1_target = _parse_stage1_capability(derivation)
            suggested_target = stage1_target
            if stage1_target and not matched_target_id:
                matched_target_id = stage1_target
            if refusal and unsupported and allow_capability_refusal:
                # The model refused against a manifest-valid class: stop here, with no Stage 2 draw and no repair call.
                _emit(progress_cb, "nl_capability_refusal", {"unsupported_class": unsupported})
                return FrontendResult(
                    ok=True, mode=mode, early_verdict=refusal, unsupported_class=unsupported, stage1_markdown=derivation,
                    refusal_reason=f"Unsupported target class {unsupported}: see the capability contract. "
                                   + _stage1_justification(derivation),
                    tier_used=s1_res.tier_used, telemetry={"stage1_tokens": list(stage1_tokens), "capability_refusal": unsupported})

    # ---- Stage 2, minimal-core mode: IntentCore draws -> assemble -> adaptive Best-of-N -> typed repair ----
    from hypo_verify.nl.frontend_core import run_core_stage2, stage2_mode

    if stage2_mode() == "core":
        return await run_core_stage2(
            prompt_nfc=prompt_nfc, derivation=derivation, llm_caller=llm_caller, locked_symbols=locked_symbols,
            locked_equation_ids=locked_equation_ids, progress_cb=progress_cb, stage1_tokens=stage1_tokens,
            matched_target_id=matched_target_id, caller_target=caller_target, suggested_target=suggested_target)

    # ---- Stage 2: Constrained blueprint projection (+ at most 1 schema re-ask) ----
    wire_schema = to_portable_wire_schema(IntentBlueprint)
    s2_sys = with_capability_contract(load_prompt_text("stage2_project.txt"), matched_target_id)
    # Never pass literature into Stage 2 (Section 3.4); only original prompt, evidence bundle, and derivation
    s2_user = _build_block_b(
        prompt=prompt_nfc,
        evidence_bundle="",
        derivation=derivation,
    )

    bp: IntentBlueprint | None = None
    last_schema_err = ""
    for stage_name in ("nl_stage2", "nl_stage2_reask"):
        _emit(progress_cb, "nl_stage2_dispatch", {"stage": stage_name})
        msgs = [{"role": "system", "content": s2_sys}, {"role": "user", "content": s2_user}]
        if stage_name == "nl_stage2_reask" and last_schema_err:
            msgs.append({
                "role": "user",
                "content": f"Your previous JSON failed schema validation: {last_schema_err}\nOutput a single valid invar.intent.v1 json object.",
            })
        s2_res = await _invoke(llm_caller, stage_name, msgs, wire_schema)
        tier_used = s2_res.tier_used or tier_used
        recovery_steps.extend(s2_res.recovery_steps)
        _emit(progress_cb, "nl_stage2_done", {"stage": stage_name, "ok": s2_res.ok, "tier": s2_res.tier_used})

        if s2_res.refused:
            return FrontendResult(
                ok=True,
                mode=mode,
                early_verdict="REFUSED_UNSUITABLE",
                refusal_reason=s2_res.refusal_reason or "Provider refused request",
                stage1_markdown=derivation,
                tier_used=tier_used,
                recovery_steps=tuple(recovery_steps),
            )
        if not s2_res.ok or s2_res.parsed is None:
            last_schema_err = s2_res.error or "No valid JSON object returned"
            continue
        try:
            bp = blueprint_from_wire(pre_normalize_raw_blueprint(s2_res.parsed), mode=mode)
            break
        except (ValidationError, ValueError) as exc:
            last_schema_err = str(exc)

    if bp is None:
        _emit(progress_cb, "nl_unresolved", {"reason": InconclusiveReasonCode.NL_SCHEMA_UNRECOVERABLE.value})
        return FrontendResult(
            ok=False,
            mode=mode,
            reason_code=InconclusiveReasonCode.NL_SCHEMA_UNRECOVERABLE,
            diagnostics=(
                DiagnosticItem(
                    error_code="E_SCHEMA",
                    offending_collection="root",
                    offending_id="root",
                    math_explanation=f"Stage 2 schema validation failed after re-ask: {last_schema_err}",
                    valid_options=[],
                ),
            ),
            stage1_markdown=derivation,
            tier_used=tier_used,
            recovery_steps=tuple(recovery_steps),
            attempt_log=({
                "attempt": 0, "pass": "stage2_schema", "fingerprint": "", "allowed_targets": [],
                "diagnostics": [{"code": "E_SCHEMA", "collection": "root", "id": "root",
                                 "message": " ".join(last_schema_err.split())[:_MESSAGE_LIMIT]}],
                "outcome": "halted: Stage 2 output never validated against invar.intent.v1",
            },),
            halt_reason="stage 2 schema validation failed after re-ask",
        )

    # ---- Deterministic compile + Line 3 bounded surgical repair (<= 2) ----
    breaker = FingerprintBreaker(max_repairs=MAX_REPAIRS)
    patch_schema = to_portable_wire_schema(BlueprintPatch)
    repair_sys = load_prompt_text("micro_repair.txt")
    drift_log: list[dict[str, str]] = []
    compile_repair_count = 0
    last_patch_error = ""
    attempt_log: list[dict[str, Any]] = []

    # A rejected patch leaves the blueprint unchanged, so recompiling it would reproduce the same diagnostics: the failed
    # attempt's compile result, diagnostic slice and log entry are carried over and only the repair call is retried.
    carried: tuple[Any, Any, dict[str, Any]] | None = None
    # Transactional repair: the pre-patch state of the last applied patch, restored if the recompile has more diagnostics.
    last_applied: tuple[IntentBlueprint, Any, Any, dict[str, Any]] | None = None

    def _unresolved(cres_: Any, active_bp_: IntentBlueprint, halt_reason_: str) -> FrontendResult:
        reason_ = _classify_unresolved_reason(cres_.diagnostics)
        _emit(progress_cb, "nl_unresolved", {
            "reason": reason_.value, "repairs": compile_repair_count, "halt_reason": halt_reason_,
            "summary": _summarize_attempt_log(attempt_log, halt_reason=halt_reason_)})
        return FrontendResult(
            ok=False,
            mode=mode,
            compile_result=cres_,
            compile_repair_count=compile_repair_count,
            reason_code=reason_,
            diagnostics=cres_.diagnostics,
            advisories=cres_.advisories,
            claim_drift_log=tuple(drift_log),
            stage1_markdown=derivation,
            tier_used=tier_used,
            recovery_steps=tuple(recovery_steps),
            attempt_log=tuple(attempt_log),
            halt_reason=halt_reason_,
        )

    while True:
        was_carried = carried is not None
        if carried is not None:
            cres, slc, entry = carried
            carried = None
            active_bp = cres.blueprint or bp
            stop = False
            _stop_reason = ""
        else:
            cres = compile_blueprint(
                bp,
                mode=mode,
                user_prompt=prompt_nfc,
                locked_symbols=locked_symbols,
            )
            if last_applied is not None:
                prev_bp, prev_cres, prev_slc, prev_entry = last_applied
                last_applied = None
                if not cres.ok and len(cres.diagnostics) > len(prev_cres.diagnostics):
                    note = (f"patch rolled back: it raised the diagnostics from {len(prev_cres.diagnostics)} to "
                            f"{len(cres.diagnostics)}")
                    _add_outcome(prev_entry, note)
                    _emit(progress_cb, "nl_repair_rejected", {"attempt": compile_repair_count, "error": note})
                    bp = prev_bp
                    last_patch_error = f"{note}; the blueprint was restored. Propose a more conservative patch."
                    if compile_repair_count >= MAX_REPAIRS:
                        return _unresolved(prev_cres, prev_bp, f"REPAIR_ROLLED_BACK: {note}")
                    carried = (prev_cres, prev_slc, prev_entry)
                    continue
        if cres.ok:
            if cres.early_verdict is not None:
                return FrontendResult(
                    ok=True,
                    mode=mode,
                    compile_result=cres,
                    compile_repair_count=compile_repair_count,
                    early_verdict=cres.early_verdict,
                    refusal_reason=bp.problem_summary if cres.early_verdict.startswith("REFUSED") else "",
                    clarification_questions=cres.clarification_questions,
                    advisories=cres.advisories,
                    claim_drift_log=tuple(drift_log),
                    stage1_markdown=derivation,
                    tier_used=tier_used,
                    recovery_steps=tuple(recovery_steps),
                    attempt_log=tuple(attempt_log),
                )
            _emit(progress_cb, "nl_sealed", {"blueprint_digest": cres.blueprint_digest, "repairs": compile_repair_count})
            return FrontendResult(
                ok=True,
                mode=mode,
                compile_result=cres,
                compile_repair_count=compile_repair_count,
                advisories=cres.advisories,
                claim_drift_log=tuple(drift_log),
                stage1_markdown=derivation,
                tier_used=tier_used,
                recovery_steps=tuple(recovery_steps),
                attempt_log=tuple(attempt_log),
            )

        if not was_carried:
            active_bp = cres.blueprint or bp
            slc = build_diagnostic_slice(
                active_bp,
                cres.diagnostics,
                attempt_number=compile_repair_count + 1,
                locked_equation_ids=locked_equation_ids,
            )
            entry = {
                "attempt": len(attempt_log) + 1,
                "pass": cres.failed_pass or "compile",
                "fingerprint": slc.diagnostic_fingerprint,
                "allowed_targets": list(slc.allowed_patch_targets),
                "diagnostics": [_brief_diagnostic(d) for d in cres.diagnostics],
                "claims": _claim_snapshot(active_bp),
                "outcome": "",
            }
            attempt_log.append(entry)
            _emit(
                progress_cb,
                "nl_diagnostics",
                {"codes": [d.error_code for d in cres.diagnostics], "attempt": compile_repair_count,
                 "attempt_number": entry["attempt"], "pass": entry["pass"], "diagnostics": entry["diagnostics"],
                 "allowed_targets": entry["allowed_targets"]},
            )
            stop, _stop_reason = breaker.should_stop(slc.diagnostic_fingerprint)
        if stop or not slc.allowed_patch_targets:
            halt_reason = (
                f"repair loop stopped ({_stop_reason or 'budget exhausted'})" if stop
                else "no diagnostic is repairable inside the patch allow-list (Claim Lock / read-only targets)"
            )
            _add_outcome(entry, f"halted: {halt_reason}")
            if may_clarify(cres.diagnostics, active_bp.clarification_needed):
                return FrontendResult(
                    ok=True,
                    mode=mode,
                    compile_result=cres,
                    compile_repair_count=compile_repair_count,
                    early_verdict="NEEDS_CLARIFICATION",
                    clarification_questions=tuple(active_bp.clarification_needed[:3]),
                    diagnostics=cres.diagnostics,
                    advisories=cres.advisories,
                    claim_drift_log=tuple(drift_log),
                    stage1_markdown=derivation,
                    tier_used=tier_used,
                    recovery_steps=tuple(recovery_steps),
                    attempt_log=tuple(attempt_log),
                    halt_reason=halt_reason,
                )
            return _unresolved(cres, active_bp, halt_reason)

        breaker.record_attempt()
        compile_repair_count += 1
        repair_stage = "nl_repair_1" if compile_repair_count == 1 else "nl_repair_2"
        _emit(
            progress_cb,
            "nl_repair",
            {
                "attempt": compile_repair_count,
                "fingerprint": slc.diagnostic_fingerprint,
                "targets": slc.allowed_patch_targets,
            },
        )
        rep_user = _build_block_b(
            prompt=prompt_nfc,
            diagnostic_slice_json=slc.model_dump_json(),
        )
        if last_patch_error:
            rep_user += f"\n\nPrevious patch was rejected by the deterministic applier: {last_patch_error}\nFix your patch operations using ONLY allowed_patch_targets."
            last_patch_error = ""
        rep_res = await _invoke(
            llm_caller,
            repair_stage,
            [{"role": "system", "content": repair_sys}, {"role": "user", "content": rep_user}],
            patch_schema,
        )
        recovery_steps.extend(rep_res.recovery_steps)
        if not rep_res.ok or rep_res.parsed is None:
            last_patch_error = rep_res.error or "No valid JSON patch returned"
            _add_outcome(entry, f"repair {compile_repair_count}: no usable patch ({' '.join(last_patch_error.split())[:120]})")
            _emit(progress_cb, "nl_repair_rejected", {"attempt": compile_repair_count, "error": last_patch_error})
            if compile_repair_count >= MAX_REPAIRS:
                return _unresolved(cres, active_bp, f"REPAIR_PATCH_REJECTED: {' '.join(last_patch_error.split())[:300]}")
            carried = (cres, slc, entry)
            continue

        try:
            patch = BlueprintPatch.model_validate(rep_res.parsed)
        except ValidationError as exc:
            last_patch_error = f"BlueprintPatch schema error: {exc}"
            _add_outcome(entry, f"repair {compile_repair_count}: patch failed schema validation")
            _emit(progress_cb, "nl_repair_rejected", {"attempt": compile_repair_count, "error": last_patch_error})
            if compile_repair_count >= MAX_REPAIRS:
                return _unresolved(cres, active_bp, f"REPAIR_PATCH_REJECTED: {' '.join(last_patch_error.split())[:300]}")
            carried = (cres, slc, entry)
            continue

        if not patch.operations and may_clarify(cres.diagnostics, patch.residual_clarification):
            return FrontendResult(
                ok=True,
                mode=mode,
                compile_result=cres,
                compile_repair_count=compile_repair_count,
                early_verdict="NEEDS_CLARIFICATION",
                clarification_questions=tuple(patch.residual_clarification[:3]),
                diagnostics=cres.diagnostics,
                advisories=cres.advisories,
                claim_drift_log=tuple(drift_log),
                stage1_markdown=derivation,
                tier_used=tier_used,
                recovery_steps=tuple(recovery_steps),
                attempt_log=tuple(attempt_log),
            )

        drift_claims = frozenset(
            d.offending_id
            for d in cres.diagnostics
            if d.offending_collection == "intent_items"
            and d.error_code in ("E_PREDICATE_DRIFT", "E_UNGROUNDED_CLAIM")
        )
        lock_before = cres.claim_lock or compute_claim_lock(active_bp)
        applied = apply_blueprint_patch(
            active_bp,
            patch,
            allowed_targets=slc.allowed_patch_targets,
            mode=mode,
            claim_lock_before=lock_before,
            drift_allowed_claim_ids=drift_claims,
            locked_equation_ids=locked_equation_ids,
        )
        if applied.ok:
            last_applied = (active_bp, cres, slc, entry)
            bp = applied.blueprint
            drift_log.extend(applied.claim_drift_log)
            last_patch_error = ""
            _add_outcome(entry, f"repair {compile_repair_count}: patch applied")
        else:
            last_patch_error = applied.error
            _add_outcome(entry, f"repair {compile_repair_count}: patch rejected ({' '.join(str(applied.error).split())[:300]})")
            _emit(progress_cb, "nl_repair_rejected", {"attempt": compile_repair_count, "error": applied.error})
            if compile_repair_count >= MAX_REPAIRS:
                return _unresolved(cres, active_bp, f"REPAIR_PATCH_REJECTED: {' '.join(str(applied.error).split())[:300]}")
            carried = (cres, slc, entry)
