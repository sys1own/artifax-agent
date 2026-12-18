"""Unified Natural-Language Compiler (`hypo_verify/nl/`).

Pure deterministic compilation (`compile_blueprint`) makes zero LLM calls and
never raises uncaught exceptions.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from pydantic import ValidationError

from hypo_verify.ir.ihcg_bridge import SealedSciIR
from hypo_verify.nl.contracts import (
    DiagnosticItem,
    IntentBlueprint,
    blueprint_from_wire,
)
from hypo_verify.nl.fidelity import FidelityResult, check_fidelity
from hypo_verify.nl.lower_sciir import ResearchLoweringResult, lower_to_sciir
from hypo_verify.nl.normalize import NormalizationResult, normalize_blueprint
from hypo_verify.nl.structure import analyze_structure
from hypo_verify.nl.unit_infer import infer_unknown_units


@dataclass(frozen=True)
class CompileResult:
    ok: bool
    mode: Literal["research"]
    blueprint: IntentBlueprint | None = None
    diagnostics: tuple[DiagnosticItem, ...] = ()
    advisories: tuple[str, ...] = ()
    claim_lock: str = ""
    blueprint_jcs: str = ""
    blueprint_digest: str = ""
    # Research outputs
    sealed_sciir: SealedSciIR | None = None
    horizon_override: tuple[float, float] | None = None
    min_steps: int | None = None
    analyses: tuple[dict[str, Any], ...] = ()
    # Refusal / clarification passthrough
    early_verdict: str | None = None
    clarification_questions: tuple[str, ...] = ()
    # Which deterministic compile pass rejected the blueprint: schema | structure | fidelity | lowering | internal.
    failed_pass: str = ""


def compile_blueprint(
    payload_or_bp: dict[str, Any] | IntentBlueprint,
    *,
    mode: Literal["research"],
    user_prompt: str,
    locked_symbols: frozenset[str] = frozenset(),
) -> CompileResult:
    """Run Line 1 -> Passes 1/3/4/5 -> Line 2 + Claim Lock -> Pass 2/6/7 deterministically.

    Never raises an uncaught exception; every failure returns `CompileResult(ok=False, diagnostics=...)`.
    """
    try:
        if isinstance(payload_or_bp, IntentBlueprint):
            bp = payload_or_bp
        else:
            bp = blueprint_from_wire(payload_or_bp, mode=mode)
    except (ValidationError, ValueError, TypeError) as exc:
        return CompileResult(
            ok=False,
            mode=mode,
            failed_pass="schema",
            diagnostics=(
                DiagnosticItem(
                    error_code="E_SCHEMA",
                    offending_collection="root",
                    offending_id="root",
                    math_explanation=f"Schema validation error: {exc}",
                    valid_options=[],
                ),
            ),
        )

    try:
        # Refusal always short-circuits immediately; NEEDS_CLARIFICATION short-circuits when
        # no formal model was produced (empty equations & families). If Stage 2 timidly set
        # NEEDS_CLARIFICATION alongside a complete model, attempt full compilation and record
        # any clarification_needed notes as non-blocking advisories (falling back to
        # NEEDS_CLARIFICATION in frontend.py if compilation fails).
        if bp.feasibility_verdict in ("REFUSED_IMPOSSIBLE", "REFUSED_UNSUITABLE"):
            return CompileResult(
                ok=True,
                mode=mode,
                blueprint=bp,
                early_verdict=bp.feasibility_verdict,
                clarification_questions=tuple(bp.clarification_needed[:3]),
            )
        if bp.feasibility_verdict == "NEEDS_CLARIFICATION" and not bp.equations and not bp.families:
            return CompileResult(
                ok=True,
                mode=mode,
                blueprint=bp,
                early_verdict="NEEDS_CLARIFICATION",
                clarification_questions=tuple(bp.clarification_needed[:3]),
            )
        promoted_advisories: list[str] = []
        if bp.feasibility_verdict == "NEEDS_CLARIFICATION" and (bp.equations or bp.families):
            promoted_advisories.extend(bp.clarification_needed)
            bp = bp.model_copy(update={"feasibility_verdict": "OPTIMAL_DIRECT"})

        # Q^7 dimensional inference: only `unknown`-unit empirical coefficients that the equations determine uniquely.
        inferred_units = infer_unknown_units(bp)
        bp = inferred_units.blueprint

        # Line 1: Deterministic normalization
        norm = normalize_blueprint(bp, user_prompt=user_prompt)
        bp = norm.blueprint
        advisories = list(promoted_advisories) + list(inferred_units.advisories) + list(norm.advisories)

        # Passes 1, 3, 4, 5: Surface grammar, DAG, bipartite matching, regimes, archetype, pools
        struct = analyze_structure(bp, mode=mode, locked_symbols=locked_symbols)
        if not struct.ok:
            return CompileResult(
                ok=False,
                mode=mode,
                blueprint=bp,
                diagnostics=struct.diagnostics,
                advisories=tuple(advisories),
                failed_pass="structure",
            )

        # Line 2: Prompt-to-model fidelity + Claim Lock
        fid = check_fidelity(bp, user_prompt=user_prompt, mode=mode)
        bp = fid.blueprint
        advisories.extend(fid.advisories)
        if not fid.ok:
            return CompileResult(
                ok=False,
                mode=mode,
                blueprint=bp,
                diagnostics=fid.diagnostics,
                advisories=tuple(advisories),
                claim_lock=fid.claim_lock,
                failed_pass="fidelity",
            )

        # Pass 2 + Pass 6-7: Lower & seal
        lowered = lower_to_sciir(
            bp,
            struct,
            user_prompt=user_prompt,
            temporal_bindings=norm.temporal_functional_bindings,
            ledger_notes=tuple(inferred_units.ledger_notes) + tuple(norm.ledger_notes),
        )
        if not lowered.ok:
            return CompileResult(
                ok=False,
                mode=mode,
                blueprint=bp,
                diagnostics=lowered.diagnostics,
                advisories=tuple(advisories),
                claim_lock=fid.claim_lock,
                blueprint_jcs=lowered.blueprint_jcs,
                blueprint_digest=lowered.blueprint_digest,
                failed_pass="lowering",
            )
        return CompileResult(
            ok=True,
            mode=mode,
            blueprint=bp,
            advisories=tuple(advisories),
            claim_lock=fid.claim_lock,
            blueprint_jcs=lowered.blueprint_jcs,
            blueprint_digest=lowered.blueprint_digest,
            sealed_sciir=lowered.sealed,
            horizon_override=lowered.horizon_override,
            min_steps=lowered.min_steps,
            analyses=lowered.analyses,
        )
    except Exception as exc:
        return CompileResult(
            ok=False,
            mode=mode,
            blueprint=bp,
            failed_pass="internal",
            diagnostics=(
                DiagnosticItem(
                    error_code="E_CONTRACT_VIOLATION",
                    offending_collection="root",
                    offending_id="root",
                    math_explanation=f"Internal compiler diagnostic: {type(exc).__name__}: {exc}",
                    valid_options=[],
                ),
            ),
        )


from hypo_verify.nl.frontend import (
    FrontendResult,
    NLCaller,
    load_prompt_text,
    run_frontend,
    sap_recover_for_structured,
)

__all__ = [
    "CompileResult",
    "FidelityResult",
    "FrontendResult",
    "NLCaller",
    "NormalizationResult",
    "ResearchLoweringResult",
    "compile_blueprint",
    "load_prompt_text",
    "run_frontend",
    "sap_recover_for_structured",
]
