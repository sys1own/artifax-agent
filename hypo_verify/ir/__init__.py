"""Scientific IR (`invar.sciir.v2`) package.

Uses PEP 562 lazy attribute loading so importing leaf `ir` modules (e.g. `ir.units`,
`ir.schema`, `ir.provenance`) never pulls in `research`, `nl`, `runtime`, or `server`.
"""
from __future__ import annotations

import importlib
from typing import Any

_EXPORTS: dict[str, tuple[str, str]] = {
    # evidence
    "AbsorbingVerdictState": ("hypo_verify.ir.evidence", "AbsorbingVerdictState"),
    "EvidenceRecord": ("hypo_verify.ir.evidence", "EvidenceRecord"),
    "InconclusiveReasonCode": ("hypo_verify.ir.evidence", "InconclusiveReasonCode"),
    "VerdictReceipt": ("hypo_verify.ir.evidence", "VerdictReceipt"),
    # ihcg_bridge
    "DOMAIN_EVIDENCE_RECORD": ("hypo_verify.ir.ihcg_bridge", "DOMAIN_EVIDENCE_RECORD"),
    "DOMAIN_IHCG_V1": ("hypo_verify.ir.ihcg_bridge", "DOMAIN_IHCG_V1"),
    "DOMAIN_KERNEL_SOURCE": ("hypo_verify.ir.ihcg_bridge", "DOMAIN_KERNEL_SOURCE"),
    "DOMAIN_SCIIR": ("hypo_verify.ir.ihcg_bridge", "DOMAIN_SCIIR"),
    "DOMAIN_VERDICT_RECEIPT": ("hypo_verify.ir.ihcg_bridge", "DOMAIN_VERDICT_RECEIPT"),
    "SealedSciIR": ("hypo_verify.ir.ihcg_bridge", "SealedSciIR"),
    "domain_commit_json": ("hypo_verify.ir.ihcg_bridge", "domain_commit_json"),
    "domain_commit_raw": ("hypo_verify.ir.ihcg_bridge", "domain_commit_raw"),
    "jcs_canonicalize": ("hypo_verify.ir.ihcg_bridge", "jcs_canonicalize"),
    "project_to_ihcg_v1": ("hypo_verify.ir.ihcg_bridge", "project_to_ihcg_v1"),
    "seal_sciir_ihcg": ("hypo_verify.ir.ihcg_bridge", "seal_sciir_ihcg"),
    # json_recovery
    "EmptyWhitespaceResponseError": ("hypo_verify.ir.json_recovery", "EmptyWhitespaceResponseError"),
    "JsonRecoveryResult": ("hypo_verify.ir.json_recovery", "JsonRecoveryResult"),
    "is_whitespace_only_response": ("hypo_verify.ir.json_recovery", "is_whitespace_only_response"),
    "recover_json_object": ("hypo_verify.ir.json_recovery", "recover_json_object"),
    # schema
    "AlgebraicClosureConfig": ("hypo_verify.ir.schema", "AlgebraicClosureConfig"),
    "Archetype": ("hypo_verify.ir.schema", "Archetype"),
    "ArchetypeConfig": ("hypo_verify.ir.schema", "ArchetypeConfig"),
    "AssumptionEntry": ("hypo_verify.ir.schema", "AssumptionEntry"),
    "BuilderStudioSpec": ("hypo_verify.ir.schema", "BuilderStudioSpec"),
    "CanonicalResearchIR": ("hypo_verify.ir.schema", "CanonicalResearchIR"),
    "ConservationPoolSpec": ("hypo_verify.ir.schema", "ConservationPoolSpec"),
    "EquationSpec": ("hypo_verify.ir.schema", "EquationSpec"),
    "ExprBinary": ("hypo_verify.ir.schema", "ExprBinary"),
    "ExprConst": ("hypo_verify.ir.schema", "ExprConst"),
    "ExprIfThenElse": ("hypo_verify.ir.schema", "ExprIfThenElse"),
    "ExprNode": ("hypo_verify.ir.schema", "ExprNode"),
    "ExprRand": ("hypo_verify.ir.schema", "ExprRand"),
    "ExprRandBinomial": ("hypo_verify.ir.schema", "ExprRandBinomial"),
    "ExprSym": ("hypo_verify.ir.schema", "ExprSym"),
    "ExprUnary": ("hypo_verify.ir.schema", "ExprUnary"),
    "FixedPointConfig": ("hypo_verify.ir.schema", "FixedPointConfig"),
    "FrozenSymbolTable": ("hypo_verify.ir.schema", "FrozenSymbolTable"),
    "IntervalBound": ("hypo_verify.ir.schema", "IntervalBound"),
    "LetBinding": ("hypo_verify.ir.schema", "LetBinding"),
    "ModelBodyDraft": ("hypo_verify.ir.schema", "ModelBodyDraft"),
    "MonteCarloConfig": ("hypo_verify.ir.schema", "MonteCarloConfig"),
    "ObligationSpec": ("hypo_verify.ir.schema", "ObligationSpec"),
    "OdePdeConfig": ("hypo_verify.ir.schema", "OdePdeConfig"),
    "ParamSweepConfig": ("hypo_verify.ir.schema", "ParamSweepConfig"),
    "RawEquationDraft": ("hypo_verify.ir.schema", "RawEquationDraft"),
    "RawLetDraft": ("hypo_verify.ir.schema", "RawLetDraft"),
    "RawObligationDraft": ("hypo_verify.ir.schema", "RawObligationDraft"),
    "SciIR": ("hypo_verify.ir.schema", "SciIR"),
    "ScientificDomain": ("hypo_verify.ir.schema", "ScientificDomain"),
    "SiDimension": ("hypo_verify.ir.schema", "SiDimension"),
    "SingleSymbolRepairPayload": ("hypo_verify.ir.schema", "SingleSymbolRepairPayload"),
    "SlotRole": ("hypo_verify.ir.schema", "SlotRole"),
    "SymbolDecl": ("hypo_verify.ir.schema", "SymbolDecl"),
    "from_macro_domain": ("hypo_verify.ir.schema", "from_macro_domain"),
    "to_macro_domain": ("hypo_verify.ir.schema", "to_macro_domain"),
    # total_fsm
    "LyapunovBudget": ("hypo_verify.ir.total_fsm", "LyapunovBudget"),
    "TotalBoundaryAdapter": ("hypo_verify.ir.total_fsm", "TotalBoundaryAdapter"),
    "classify_exception_to_reason": ("hypo_verify.ir.total_fsm", "classify_exception_to_reason"),
    # typechecker
    "ScopeCheckOutcome": ("hypo_verify.ir.typechecker", "ScopeCheckOutcome"),
    "parse_sci_expr": ("hypo_verify.ir.typechecker", "parse_sci_expr"),
    "scope_check_and_lower": ("hypo_verify.ir.typechecker", "scope_check_and_lower"),
}

__all__ = sorted(_EXPORTS)


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    mod = importlib.import_module(mod_name)
    val = getattr(mod, attr_name)
    globals()[name] = val
    return val


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
