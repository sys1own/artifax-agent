"""Research Mode adapter for `hypo_verify/nl/` (unified v2 NL compiler)."""
from __future__ import annotations

import asyncio
import inspect
import json
import re
from typing import Any, Callable, Optional

from hypo_verify.ir.capabilities import infer_target_id
from hypo_verify.ir.lower import sciir_to_research_blueprint
from hypo_verify.nl.contracts import IntentBlueprint
from hypo_verify.nl.contrast import is_statistical_claim
from hypo_verify.nl.frontend import FrontendResult, NLCaller, run_frontend
from hypo_verify.research.claims import (
    ClaimRecord,
    ClaimRole,
    ClaimSet,
    Relation,
    SpanRef,
    detect_contradiction,
)
from hypo_verify.research.fidelity import compute_equilibrium_analytics
from hypo_verify.research.formalization import FormalizationError
from hypo_verify.research.report import concise_title
from hypo_verify.research.sealed_plan import _parse_planned_blueprint, finalize_sealed_blueprint
from hypo_verify.schemas.research import FeasibilityAssessment, FeasibilityVerdict

_SIMPLE_CLAIM_RE = re.compile(
    r"^\s*([A-Za-z][A-Za-z0-9_]*)\s*(<=|>=|<|>|==)\s*([+\-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+\-]?\d+)?)\s*$"
)
_REL_MAP = {
    "<=": Relation.LE,
    "<": Relation.LT,
    ">=": Relation.GE,
    ">": Relation.GT,
    "==": Relation.EQ,
}
_ROLE_MAP = {
    "HYPOTHESIS_CLAIM": ClaimRole.HYPOTHESIS,
    "OPERATING_DOMAIN": ClaimRole.OPERATING_DOMAIN,
    "SIMULATION_CONFIG": ClaimRole.SIMULATION_SETTING,
    "DEFINITIONAL_IDENTITY": ClaimRole.OPERATING_DOMAIN,
    "REQUESTED_QUANTITY": ClaimRole.REQUESTED_QUANTITY,
    "BUILDER_SOFTWARE_REQUIREMENT": ClaimRole.REQUESTED_QUANTITY,
}


def _build_claim_set(blueprint: IntentBlueprint, prompt: str) -> ClaimSet:
    records: list[ClaimRecord] = []
    for idx, item in enumerate(blueprint.intent_items, start=1):
        role = _ROLE_MAP.get(item.role, ClaimRole.REQUESTED_QUANTITY)
        m = _SIMPLE_CLAIM_RE.match(item.predicate_expr)
        sym = m.group(1) if m else ""
        rel = _REL_MAP[m.group(2)] if m else Relation.NONE
        val = m.group(3) if m else None
        q = item.source_quote or item.predicate_expr
        pos = prompt.find(q) if q else -1
        start = max(0, pos)
        end = start + max(1, len(q))
        records.append(
            ClaimRecord(
                id=f"c{idx}",
                role=role,
                modality="REQUIREMENT" if item.role in ("OPERATING_DOMAIN", "ASSUMPTION") else "CLAIM",
                subject=sym or item.id,
                symbol=sym or None,
                relation=rel,
                value=val,
                unit=item.unit or None,
                span=SpanRef(start=start, end=end, quote=q[:200] or item.id),
            )
        )
    qk_str = (
        blueprint.question_kind
        if blueprint.question_kind in ("POLAR", "EXISTENTIAL", "UNIVERSAL", "COMPUTE", "DESIGN", "MIXED")
        else "MIXED"
    )
    return ClaimSet(
        question_kind=qk_str,  # type: ignore[arg-type]
        records=records,
    )


def _make_feasibility(
    verdict_str: str, summary: str, clarification: tuple[str, ...] = (), *,
    matched_target_id: str | None = None, unsupported_class: str | None = None, advisories: tuple[str, ...] = (),
) -> FeasibilityAssessment:
    try:
        v = FeasibilityVerdict(verdict_str)
    except ValueError:
        v = FeasibilityVerdict.OPTIMAL_DIRECT
    return FeasibilityAssessment(
        verdict=v,
        rationale=summary or verdict_str,
        violated_boundary=summary if verdict_str.startswith("REFUSED") else None,
        questions=list(clarification),
        advisories=list(advisories),
        matched_target_id=None if verdict_str.startswith("REFUSED") else matched_target_id,
        unsupported_class=unsupported_class,
        assessed_by="llm",
    )


def _advisory_notes(target_id: str | None) -> tuple[str, ...]:
    """A compiled model that matches an ADVISORY target carries the statement that no verified verdict is possible."""
    from hypo_verify.ir.capabilities import get_manifest

    from hypo_verify.config import mc_statistical_certification

    spec = get_manifest().advisory_target(target_id)
    if spec is None:
        return ()
    if spec.target_id == "MONTE_CARLO_PROBABILITY_CONTRAST" and mc_statistical_certification():
        return (f"Capability contract: {spec.target_id} is judged by Statistical Certification (Finite-Sample Clopper-Pearson), "
                "which is wrong with probability at most alpha and is not a deterministic proof.",)
    return (f"Capability contract: {spec.target_id} is an advisory target. {spec.evidence_note}",)


def _target_id_for_compiled(blueprint: IntentBlueprint, sciir: dict[str, Any]) -> str | None:
    """Deterministic target id of a compiled model: derived from what was sealed, never from a model's say-so."""
    claims = [i for i in blueprint.intent_items if i.role == "HYPOTHESIS_CLAIM"]
    searched = sum(
        1 for s in blueprint.symbols
        if s.role == "parameter" and s.domain_low.strip() and s.domain_high.strip() and s.domain_low.strip() != s.domain_high.strip())
    ops = tuple(f.op for f in blueprint.functionals)
    global_ext = any(a.justification == "certified_global_extremum" for a in blueprint.assumptions_ledger)
    return infer_target_id(
        archetype=str(sciir.get("archetype") or ""), has_claim=bool(claims),
        quantifiers=tuple(c.quantifier for c in claims), functional_ops=ops, searched_params=searched,
        has_global_extremum=global_ext,
        has_statistical_claim=any(is_statistical_claim(c.predicate_expr) for c in claims))


def _compute_analyses_if_requested(blueprint: IntentBlueprint, analyses: tuple[dict[str, Any], ...]) -> dict[str, Any]:
    if not analyses:
        return {}
    rhs_by_state: dict[str, str] = {}
    for eq in blueprint.equations:
        if eq.form == "ode" and eq.lhs.startswith("d(") and ")/" in eq.lhs:
            st = eq.lhs[2 : eq.lhs.index(")")]
            rhs_by_state[st] = eq.rhs
    params: dict[str, float] = {}
    init_guess: dict[str, float] = {}
    for s in blueprint.symbols:
        if s.value_expr.strip():
            try:
                v = float(s.value_expr)
                if s.role == "state":
                    init_guess[s.name] = v
                elif s.role in ("parameter", "constant"):
                    params[s.name] = v
            except ValueError:
                pass
    results: dict[str, Any] = {}
    for an in analyses:
        states = list(an.get("states") or [])
        if states and all(st in rhs_by_state for st in states):
            try:
                sens_p = [an["parameter"]] if an.get("parameter") else []
                res = compute_equilibrium_analytics(
                    states,
                    rhs_by_state,
                    params,
                    {st: init_guess.get(st, 1.0) for st in states},
                    sensitivity_params=sens_p,
                )
                results[str(an.get("id") or "analysis")] = res
            except Exception as exc:
                results[str(an.get("id") or "analysis")] = {"error": str(exc)}
    return results


async def plan_with_nl_frontend(
    question: str,
    *,
    nl_caller: NLCaller,
    literature: str = "",
    extra_context: str = "",
    progress_cb: Optional[Callable[[str, dict[str, Any]], Any]] = None,
    assume_feasible: bool = False,
    parse_blueprint_fn: Optional[Callable[..., dict[str, Any]]] = None,
    matched_target_id: Optional[str] = None,
) -> dict[str, Any]:
    """Full Research Mode planning via `hypo_verify/nl/` (unified v2 NL compiler).

    No silent fallback to legacy paths. Failure ends in refusal, clarification, or
    `FormalizationError` carrying diagnostics for `TotalBoundaryAdapter`.
    """
    parse_fn = parse_blueprint_fn or _parse_planned_blueprint

    def _sync_progress(event: str, payload: dict[str, Any]) -> None:
        if progress_cb is None:
            return
        try:
            res = progress_cb(event, {"stage": "PLAN", **payload})
            if inspect.isawaitable(res):
                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(res)
                except RuntimeError:
                    pass
        except Exception:
            pass

    if not assume_feasible:
        # Vocabulary-level capability pre-check: a request in an unsupported class never spends a Stage 1/2 or repair call.
        from hypo_verify.research.feasibility import detect_unsupported_class, unsupported_class_assessment

        class_id = detect_unsupported_class(question)
        if class_id:
            return {
                "feasibility": unsupported_class_assessment(class_id),
                "blueprint": None,
                "source": "capability_precheck",
                "nl_report": {"early_verdict": "REFUSED_UNSUITABLE", "unsupported_class": class_id, "llm_calls": 0},
            }

    fe: FrontendResult = await run_frontend(
        question,
        mode="research",
        llm_caller=nl_caller,
        evidence_bundle=extra_context,
        literature=literature,
        progress_cb=_sync_progress,
        matched_target_id=matched_target_id,
        allow_capability_refusal=not assume_feasible,
    )
    nl_report = fe.to_report_dict()

    # Early refusal or clarification from Stage 1 / Stage 2 / Repair
    if fe.early_verdict is not None:
        feas = _make_feasibility(
            fe.early_verdict,
            fe.refusal_reason or (fe.compile_result.blueprint.problem_summary if fe.compile_result and fe.compile_result.blueprint else fe.early_verdict),
            fe.clarification_questions,
            matched_target_id=fe.matched_target_id or matched_target_id, unsupported_class=fe.unsupported_class,
        )
        return {
            "feasibility": feas,
            "blueprint": None,
            "source": "llm_nl_v2",
            "nl_report": nl_report,
        }

    if not fe.ok or fe.compile_result is None or fe.compile_result.sealed_sciir is None or fe.compile_result.blueprint is None:
        summary = fe.failure_summary()
        raise FormalizationError([{
            "attempt": fe.compile_repair_count + 1,
            "ok": False,
            "error_type": "NLFrontendUnresolvedError",
            "code": fe.reason_code.value,
            # The concrete ErrorCode(s), compile pass and offending id of every attempt are part of the message itself.
            "error": f"{fe.reason_code.value}: {summary or 'NL compiler produced no sealed SciIR and recorded no diagnostics'}",
            "diagnostics": [d.model_dump(mode="json") for d in fe.diagnostics],
            "compile_attempts": [dict(a) for a in fe.attempt_log],
            "halt_reason": fe.halt_reason,
            "nl_report": nl_report,
        }])

    cres = fe.compile_result
    bp = cres.blueprint
    sealed = cres.sealed_sciir

    # SMT contradiction check on ClaimSet (Section 3.4: UNSAT overrides model verdict)
    claim_set = _build_claim_set(bp, question)
    contradiction, _adv = await asyncio.to_thread(detect_contradiction, claim_set)
    if contradiction is not None and not assume_feasible:
        feas = _make_feasibility(
            "REFUSED_IMPOSSIBLE",
            f"Contradictory constraints detected by SMT: {contradiction}",
        )
        return {
            "feasibility": feas,
            "blueprint": None,
            "source": "llm_nl_v2",
            "nl_report": {**nl_report, "smt_contradiction": contradiction},
        }

    sciir_doc = json.loads(sealed.canonical_sciir_jcs)
    compiled_target = _target_id_for_compiled(bp, sciir_doc)
    nl_report["matched_target_id"] = nl_report.get("matched_target_id") or compiled_target
    feas = _make_feasibility(
        bp.feasibility_verdict, bp.problem_summary, matched_target_id=compiled_target,
        advisories=_advisory_notes(compiled_target) if compiled_target else (
            "Capability contract: this model compiled but matches no certified target class "
            "(see GET /api/v1/capabilities); a certified verdict is not expected.",))

    sciir_bp_dict = await asyncio.to_thread(
        sciir_to_research_blueprint,
        sealed,
        user_prompt=question,
        title=concise_title(bp.problem_summary, 110),
        question_kind=bp.question_kind,
        horizon_override=cres.horizon_override,
        min_steps=cres.min_steps,
    )
    # Optional equilibrium/Jacobian/sensitivity analytics
    analyses_res = await asyncio.to_thread(_compute_analyses_if_requested, bp, cres.analyses)

    preflight_notes: list[dict[str, Any]] = []
    finalized = await finalize_sealed_blueprint(
        diagnostics_sink=preflight_notes,
        sealed=sealed,
        sciir_bp_dict=sciir_bp_dict,
        question=question,
        feasibility=feas,
        source="llm_nl_v2",
        parse_blueprint_fn=parse_fn,
        extra_result={
            "nl_report": nl_report,
            "intent_blueprint_jcs": cres.blueprint_jcs,
            "compile_repair_count": fe.compile_repair_count,
            "equilibrium_analytics": analyses_res,
            "sealed_sciir": sealed,
            "sci_ir": sciir_doc,
            "matched_target_id": compiled_target,
        },
    )
    if finalized is None:
        raise FormalizationError([{
            "attempt": fe.compile_repair_count + 1,
            "ok": False,
            "error_type": "NLPreflightFailedError",
            "code": "NL_FRONTEND_UNRESOLVED",
            "error": "NL_FRONTEND_UNRESOLVED: compiled SciIR failed blueprint preflight"
                     + ("; " + "; ".join(f"{n.get('code')}: {n.get('message')}" for n in preflight_notes[:4])
                        if preflight_notes else ""),
            "diagnostics": [d.model_dump(mode="json") for d in fe.diagnostics] + preflight_notes,
            "nl_report": nl_report,
        }])

    return finalized
