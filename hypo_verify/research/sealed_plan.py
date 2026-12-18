"""Post-seal gate sequence used by `research/nl_plan.py`.

1. `claims.classify_obligations` (SymPy + Z3)
2. `claim_ledger.verify_claim_fidelity` (Z3 on inlined expression)
3. `blueprint_compiler.compile_and_preflight_blueprint` (Z3 + interval)
4. `_parse_planned_blueprint` (validated `ResearchBlueprint` with compiled IHCG evidence)
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Callable, Optional

from hypo_verify.ir.ihcg_bridge import SealedSciIR
from hypo_verify.ir.schema import SlotRole
from hypo_verify.research.blueprint_compiler import compile_and_preflight_blueprint
from hypo_verify.research.claim_ledger import (
    boundary_target_span,
    bind_reserved_aliases,
    extract_claim_ledger,
    verify_claim_fidelity,
)
from hypo_verify.research.claims import classify_obligations
from hypo_verify.research.formalization import FormalizationError
from hypo_verify.research.meaningfulness import asks_only_existence
from hypo_verify.schemas.research import ResearchBlueprint, coerce_assumption_entry


_COMPARISON_WORDING = re.compile(
    r"(?i)[<>≤≥]|\\(?:geq?|leq?|gt|lt)(?![a-z])|\b(?:exceed\w*|greater|larger|higher|bigger|less|smaller|lower|"
    r"below|above|at least|at most|more than|no more than)\b")


async def _with_advisory(sealed: Any, message: str, diagnostic: dict[str, Any]) -> str:
    """Append the advisory fixed-input claim check (P1-8 A2) to a planning failure's message; the failure and its code are unchanged.

    Never raises and never alters a verdict: any problem leaves the message as it was."""
    try:
        from .fixed_claims import collect_claim_check, one_line_summary
        check = await asyncio.to_thread(collect_claim_check, sealed.ir.to_rust_json())
        if check and check.get("claims"):
            diagnostic["claim_check"] = check
            return message + " | " + one_line_summary(check)
    except Exception:  # noqa: BLE001 - an advisory must never change or hide the failure
        pass
    return message


async def finalize_sealed_blueprint(
    *,
    sealed: SealedSciIR,
    sciir_bp_dict: dict[str, Any],
    question: str,
    feasibility: Any,
    source: str,
    parse_blueprint_fn: Optional[Callable[..., Any]] = None,
    extra_result: Optional[dict[str, Any]] = None,
    diagnostics_sink: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any] | None:
    """Run obligation classification, claim fidelity, preflight, and blueprint parsing.

    Raises `FormalizationError` on `TAUTOLOGICAL_TARGET`, `CLAIM_UNCOVERED`, or
    `NONTRIVIALITY_UNDECIDED`. Returns `None` if preflight fails without raising
    (the caller raises a typed error).
    """
    parse_blueprint_fn = parse_blueprint_fn or _parse_planned_blueprint
    ihcg_pack = sciir_bp_dict.get("ihcg_evidence") or {}
    ihcg_ev = ihcg_pack.get("evidence") or {}
    obligations = ihcg_ev.get("obligations") or []
    claim_box = ihcg_ev["claim_bounds"] if "claim_bounds" in ihcg_ev else (ihcg_pack.get("domain") or {})
    equations = ihcg_ev.get("equations") or {}
    env_assumptions = ihcg_ev.get("environmental_assumptions") or []
    # A static sweep with stated ranges is verified by a proof certificate, so a claim that is true through the model's
    # equations must reach the gates instead of being refused here as "domain-entailed".
    model_proof_eligible = (
        str(ihcg_pack.get("archetype")) == "PARAM_SWEEP"
        and ihcg_ev.get("quantifier_mode") in ("FORALL", "EXISTS")
        and any(float(hi) > float(lo) for lo, hi in (ihcg_ev.get("claim_bounds") or {}).values())
        and bool(equations)
        and all(isinstance(v, dict) and v.get("kind", "ALGEBRAIC") == "ALGEBRAIC" for v in equations.values())
    )

    # "Is there an equilibrium in these ranges?" asserts nothing beyond them; see `asks_only_existence`. A question that
    # words a comparison asks for more than that, so a claim that merely repeats the ranges has dropped something.
    existence_only = not _COMPARISON_WORDING.search(question) and asks_only_existence(
        str(ihcg_pack.get("archetype")), str(ihcg_ev.get("quantifier_mode")), equations, ihcg_ev.get("claim_bounds"),
        [str(o.get("expression") or "") for o in obligations
         if str(o.get("obligation_class") or "HYPOTHESIS_TARGET") == "HYPOTHESIS_TARGET"])

    # Step 1: `claims.classify_obligations` (Section 5.6)
    _classify_undecided: dict[str, Any] | None = None
    if obligations and not ihcg_ev.get("claimless"):
        alg_defs = {
            k: str(v.get("expression", ""))
            for k, v in equations.items()
            if isinstance(v, dict) and v.get("kind") != "ODE_RHS" and v.get("expression")
        }
        pools = [
            {
                "member_states": list(p.member_states),
                "stoichiometry": list(p.stoichiometry),
                "expected_total": float(p.expected_total),
            }
            for p in getattr(sealed.ir, "conservation_pools", ())
        ]
        cls_res = await asyncio.to_thread(
            classify_obligations,
            obligations,
            alg_defs,
            env_assumptions,
            claim_box,
            conservation_pools=pools,
            model_proof_eligible=model_proof_eligible,
        )
        if cls_res.get("abort_tautological") and not existence_only:
            message = "TAUTOLOGICAL_TARGET: hypothesis obligation is definitional or domain-entailed"
            boundary_asked = ihcg_ev.get("quantifier_mode") == "BOUNDARY" or bool(boundary_target_span(question))
            if boundary_asked and "DOMAIN_ENTAILED" in (cls_res.get("classifications") or {}).values():
                # a boundary was asked for and the claim holds everywhere: say what that means, certify nothing
                message += " (no transition in the stated domain)"
            diagnostic: dict[str, Any] = {"code": "TAUTOLOGICAL_TARGET", "classifications": cls_res.get("classifications", {})}
            message = await _with_advisory(sealed, message, diagnostic)
            raise FormalizationError([{
                "attempt": 1,
                "ok": False,
                "error_type": "TautologicalTargetError",
                "code": "TAUTOLOGICAL_TARGET",
                "error": message,
                "diagnostics": [diagnostic],
            }])
        if any(v == "UNDECIDED" for v in (cls_res.get("classifications") or {}).values()):
            _classify_undecided = cls_res.get("classifications", {})
        # Prune DEFINITIONAL / DOMAIN_ENTAILED auxiliaries if any
        pruned_ids = {str(ob.get("id")) for ob in (cls_res.get("pruned_auxiliary") or [])}
        if pruned_ids:
            ihcg_ev["obligations"] = [ob for ob in obligations if str(ob.get("id")) not in pruned_ids]

    # Step 2: `claim_ledger.verify_claim_fidelity`
    ledger = bind_reserved_aliases(extract_claim_ledger(question), sealed.ir.symbols)
    fidelity_diags = [] if ihcg_ev.get("claimless") else await asyncio.to_thread(
        verify_claim_fidelity,
        ledger,
        ihcg_ev.get("obligations") or [],
        env_assumptions,
        claim_box,
        equations=equations,
        model_proof_eligible=model_proof_eligible,
        existence_only=existence_only,
        locked_constants={
            symbol.name: ihcg_ev["control_values"][symbol.name]
            for symbol in sealed.ir.symbols
            if symbol.role == SlotRole.CONSTANT and symbol.name in (ihcg_ev.get("control_values") or {})
        },
    )
    if _classify_undecided is not None and not ihcg_ev.get("claimless"):
        # The first-pass classifier cannot bound pinned constants (it boxes them at +-1e6), so a transcendental claim is
        # UNDECIDED there. `verify_claim_fidelity` re-decides every hypothesis obligation under the pinned constants; an
        # obligation it accepted (no TAUTOLOGICAL/UNDECIDED finding of its own) is nontrivial, so it supersedes the weaker answer.
        flagged = {str((getattr(d, "detail", None) or {}).get("obligation_id"))
                   for d in fidelity_diags if getattr(d, "code", "") in ("TAUTOLOGICAL_TARGET", "NONTRIVIALITY_UNDECIDED")}
        decided = {str(ob.get("id")) for ob in (ihcg_ev.get("obligations") or [])
                   if str(ob.get("obligation_class") or "HYPOTHESIS_TARGET") == "HYPOTHESIS_TARGET"} - flagged
        if not {k for k, v in _classify_undecided.items() if v == "UNDECIDED" and str(k) not in decided}:
            _classify_undecided = None
    if any(getattr(d, "code", "") == "TAUTOLOGICAL_TARGET" for d in fidelity_diags):
        diags = [{"code": d.code, "message": d.message, "detail": d.detail} for d in fidelity_diags]
        extra: dict[str, Any] = {}
        message = await _with_advisory(
            sealed, "TAUTOLOGICAL_TARGET: TRIVIAL_DEDUCIBLE_WITHOUT_MODEL — claim is entailed without model dynamics", extra)
        if extra:
            diags = diags + [extra]
        raise FormalizationError([{
            "attempt": 1,
            "ok": False,
            "error_type": "TautologicalTargetError",
            "code": "TAUTOLOGICAL_TARGET",
            "error": message,
            "diagnostics": diags,
        }])
    if any(getattr(d, "code", "") == "CLAIM_UNCOVERED" for d in fidelity_diags):
        raise FormalizationError([{
            "attempt": 1,
            "ok": False,
            "error_type": "ClaimUncoveredError",
            "code": "CLAIM_UNCOVERED",
            "error": "CLAIM_UNCOVERED: prompt claim thresholds are missing from HYPOTHESIS_TARGET obligations: "
                     + "; ".join(str(d.message)[:220] for d in fidelity_diags if getattr(d, "code", "") == "CLAIM_UNCOVERED")[:900],
            "diagnostics": [{"code": d.code, "message": d.message, "detail": d.detail} for d in fidelity_diags],
        }])
    if any(getattr(d, "code", "") == "NONTRIVIALITY_UNDECIDED" for d in fidelity_diags) or _classify_undecided is not None:
        diags = (
            [{"code": d.code, "message": d.message, "detail": d.detail} for d in fidelity_diags]
            if fidelity_diags
            else [{"code": "NONTRIVIALITY_UNDECIDED", "classifications": _classify_undecided}]
        )
        extra: dict[str, Any] = {}
        message = await _with_advisory(sealed, "NONTRIVIALITY_UNDECIDED: could not establish claim nontriviality", extra)
        if extra:
            diags = diags + [extra]
        raise FormalizationError([{
            "attempt": 1,
            "ok": False,
            "error_type": "NontrivialityUndecidedError",
            "code": "NONTRIVIALITY_UNDECIDED",
            "error": message,
            "diagnostics": diags,
        }])

    # Step 3: `compile_and_preflight_blueprint`
    preflight = await asyncio.to_thread(
        compile_and_preflight_blueprint,
        sciir_bp_dict,
        sciir_bp_dict["ihcg_evidence"],
        question=question,
        run_z3_preflight=True,
    )
    if any(d.code == "PREFLIGHT_TAUTOLOGICAL" for d in preflight.diagnostics):
        diags = [d.to_dict() for d in preflight.diagnostics]
        extra: dict[str, Any] = {}
        message = await _with_advisory(
            sealed, "TAUTOLOGICAL_TARGET: TRIVIAL_DEDUCIBLE_WITHOUT_MODEL — claim holds tautologically without model dynamics", extra)
        if extra:
            diags = diags + [extra]
        raise FormalizationError([{
            "attempt": 1,
            "ok": False,
            "error_type": "TautologicalTargetError",
            "code": "TAUTOLOGICAL_TARGET",
            "error": message,
            "diagnostics": diags,
        }])

    if preflight.ok and not (
        boundary_target_span(question)
        and (ihcg_ev.get("claimless") or ihcg_ev.get("quantifier_mode") != "BOUNDARY")
    ):
        validated_bp = parse_blueprint_fn(
            {**preflight.compiled_blueprint, "ihcg_evidence": preflight.compiled_ihcg_pack},
            question,
            require_evidence=True,
        )
        out: dict[str, Any] = {
            "feasibility": feasibility,
            "blueprint": validated_bp,
            "source": source,
            "claim_fidelity_warnings": [str(d) for d in fidelity_diags],
            "preflight": preflight,
        }
        if extra_result:
            out.update(extra_result)
        return out

    if diagnostics_sink is not None:
        # The caller raises the typed error; give it the reason instead of an opaque None.
        if not preflight.ok:
            notes = [
                {"code": str(getattr(d, "code", "PREFLIGHT")), "message": " ".join(str(getattr(d, "message", d)).split())[:240]}
                for d in (preflight.diagnostics or [])
            ]
            diagnostics_sink.extend(notes or [{"code": "PREFLIGHT_FAILED", "message": "preflight rejected the compiled blueprint"}])
        else:
            diagnostics_sink.append({
                "code": "BOUNDARY_QUESTION_NOT_BOUNDARY_MODE",
                "message": "the prompt asks for a boundary, but the sealed model's quantifier mode is "
                           f"{ihcg_ev.get('quantifier_mode')!r} (claimless={bool(ihcg_ev.get('claimless'))})"})
    return None


_SLOT_ALLOWED = frozenset({
    "symbol", "slot_idx", "si_dim", "role", "semantic_tag", "unit_scale",
    "is_falsification_target", "stochastic_role", "value", "prompt_symbol",
    "si_unit", "initial_value", "bounds",
})


def normalize_blueprint_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Project a sealed blueprint dict onto the ``ResearchBlueprint`` schema.

    Sealed payloads come from ``sciir_to_research_blueprint`` and are already
    schema-exact; this only drops unknown keys (the models forbid extras) and
    coerces assumption-ledger entries. It never rewrites slots, contracts or code.
    """
    if not isinstance(data, dict):
        return {}
    out = {k: data[k] for k in ResearchBlueprint.model_fields if k in data}
    if isinstance(out.get("typed_slots"), list):
        out["typed_slots"] = [
            {k: v for k, v in s.items() if k in _SLOT_ALLOWED} if isinstance(s, dict) else s
            for s in out["typed_slots"]
        ]
    ledger = out.get("assumptions_ledger")
    if isinstance(ledger, list):
        out["assumptions_ledger"] = [c for c in (coerce_assumption_entry(i) for i in ledger) if c is not None]
    elif ledger is not None:
        out.pop("assumptions_ledger", None)
    return out


def parse_blueprint(payload: dict[str, Any], *, question_kind: str = "MIXED") -> ResearchBlueprint:
    from hypo_verify.research import meaningfulness as m
    from hypo_verify.research.formal_evidence import attach_formal_evidence
    from hypo_verify.research.ihcg_derivation import derive_ihcg_evidence

    blueprint = ResearchBlueprint.model_validate(normalize_blueprint_payload(payload))
    for idx, raw_slot in enumerate(blueprint.typed_slots or ()):
        slot_dict = raw_slot.model_dump(exclude_none=True) if hasattr(raw_slot, "model_dump") else dict(raw_slot)
        check = {k: v for k, v in slot_dict.items() if k not in {"value", "prompt_symbol", "si_unit", "initial_value", "bounds"}}
        if check.get("role") == "TIME_STEP":
            check["role"] = "DYNAMIC_STATE"
        if check.get("slot_idx") is None:
            sym = check.get("symbol")
            resolved_idx = blueprint.variable_map.get(sym)
            if resolved_idx is None:
                raise ValueError(
                    f"typed_slots[{idx}] symbol {sym!r} has no slot_idx and is missing from "
                    f"variable_map (keys={sorted(blueprint.variable_map)})"
                )
            check["slot_idx"] = resolved_idx
        spec_obj = m.SlotSpec.model_validate_json(json.dumps(check, allow_nan=False))
        if spec_obj.stochastic_role and spec_obj.role != "CONTROL_PARAM":
            raise ValueError(
                f"typed_slots[{idx}] ({spec_obj.symbol!r}): stochastic_role={spec_obj.stochastic_role!r} "
                f"requires role='CONTROL_PARAM' (got role={spec_obj.role!r})"
            )
    if blueprint.typed_slots:
        mapped_indices = {v for v in blueprint.variable_map.values() if isinstance(v, int)}
        if mapped_indices:
            for contract in blueprint.contracts:
                for inv in contract.invariants:
                    for idx_str in re.findall(r"(?:state|buf\.data|data)\[(\d+)\]", str(inv.assertion or "")):
                        if int(idx_str) not in mapped_indices:
                            raise ValueError(
                                f"contract {contract.contract_id} invariant references state[{idx_str}] "
                                f"which is not in variable_map (mapped_indices={sorted(mapped_indices)})"
                            )
    if blueprint.ihcg_evidence is not None:
        pack = derive_ihcg_evidence(
            blueprint.research_prompt or blueprint.falsifiable_hypothesis,
            blueprint.model_dump(),
            blueprint.ihcg_evidence,
        )
        blueprint = blueprint.model_copy(update={"ihcg_evidence": pack})
    return attach_formal_evidence(blueprint, question_kind=question_kind)


def _parse_planned_blueprint(payload, question, *, require_evidence=False, question_kind=None):
    from hypo_verify.research import meaningfulness as m
    from hypo_verify.research.epistemic import compile_blueprint_ihcg

    blueprint = parse_blueprint({**payload, "research_prompt": question}, question_kind=question_kind or "MIXED")
    pack = blueprint.ihcg_evidence
    if pack is None:
        if require_evidence:
            raise ValueError("FORMAL_EVIDENCE_MISSING: planned blueprint requires compiled ihcg_evidence")
        return blueprint
    if pack["evidence"].get("claimless"):
        blueprint = blueprint.model_copy(update={"falsifiable_hypothesis": question})
    graph = m.IhcgCompiler().compile_from_prompt(
        question, **{k: v for k, v in pack.items() if k not in {"extensions", "execution", "notes"}})
    for extension in pack.get("extensions", ()):
        graph = m.IhcgCompiler().extend_stage(graph, question, extension["evidence"], extension["domain"], extension["archetype"])
    compile_blueprint_ihcg(blueprint)
    return blueprint
