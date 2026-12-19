"""Deterministic failure-code -> structured hint translators (Layer 4, zero LLM, bounded, no exec/eval/sympify).

Every rejection site of the control plane (translation / projection, Falsum envelope, consistency gates, outcome strings) is turned
into one `StructuredFailureHint`: a failure KIND, a PHYSICS-vs-MECHANICAL family, the pipeline STAGE reached, the exact offenders
and a machine-generated imperative of at most 260 characters. Hints are built from structured fields (never from regex over model
prose; the few `text` rows only classify a verifier code already carried as a string). The table is total over the gate codes:
`tests/artifax/test_problem_space_probing.py::test_failure_code_table_is_total` enumerates every `L[1-4]_...` literal in the
deterministic layers and fails if one has no row.
"""
from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from ..composition.rhs_expr import RhsError, eval_rhs_ast, rhs_ast
from ..schemas.problem_space import FailureKind, Stage, StructuredFailureHint
from .diagnostics import truncate_words

__all__ = ["Row", "TABLE", "table_row", "from_outcome_code", "from_projection_failure", "from_proposal_rejection",
           "from_envelope", "from_block", "law_range_probe", "is_mechanical", "DIRECTIVE_MAX", "hint_id"]

DIRECTIVE_MAX = 260
K = FailureKind
PHYS, MECH = "PHYSICS", "MECHANICAL"


@dataclass(frozen=True)
class Row:
    kind: FailureKind
    family: str
    directive: str
    transition: str = "NONE"
    stage: Stage = Stage.SCHEMA
    retry: bool = True


# code (exact or `PREFIX*`) -> Row. Templates take `{o}` = offenders joined, `{d}` = detail snippet.
TABLE: dict[str, Row] = {
    # --- A. translation, projection, proposal contract
    "E_SCHEMA": Row(K.SCHEMA_OR_AST_ERROR, MECH, "Output must match the schema: fix fields {o}.", stage=Stage.SCHEMA),
    "CALL1_EMPTY_REASONING": Row(K.SOLVER_OR_BUDGET_LIMIT, MECH, "The reasoning reply was empty: answer compactly and end with the law and claim.", stage=Stage.SCHEMA),
    "CALL2_PARSE_FAILED": Row(K.SCHEMA_OR_AST_ERROR, MECH, "The translator could not parse the conclusion: state the law as one explicit equation per line.", stage=Stage.SCHEMA),
    "PROPOSAL_CONTRACT": Row(K.SCHEMA_OR_AST_ERROR, MECH, "{d}", stage=Stage.SCHEMA),
    "INTERVAL_DEPENDENCY_OVERAPPROXIMATION": Row(K.INTERVAL_DEPENDENCY, MECH, "{d}", "TO_BLOCKED_FORMULATION", Stage.PROJECTION),
    "DENOMINATOR_POLE": Row(K.DOMAIN_POLE, MECH, "Denominator {o} reaches a pole inside the box: restrict the searched box to a strictly non-singular subdomain or split regimes; factoring cannot remove a true pole.", "TO_BLOCKED_FORMULATION", Stage.PROJECTION),
    "DERIVED_DOMAIN_UNBOUNDED": Row(K.INTERVAL_DEPENDENCY, MECH, "A derived denominator {o} is not provably bounded away from zero: rewrite it as a sum of strictly positive terms (factor a^n-b^n) and keep box, units and physics.", "TO_BLOCKED_FORMULATION", Stage.PROJECTION),
    "NATIVE_HEALING_DOMAIN_MISMATCH": Row(K.SOLVER_OR_BUDGET_LIMIT, MECH, "A swept divisor {o} falls below the verifier's 1e-12 floor: restate the law in scaled units so every swept term is O(1); keep the physics.", "TO_BLOCKED_FORMULATION", Stage.PROJECTION),
    "E_DIVISOR_BELOW_FLOOR": Row(K.SOLVER_OR_BUDGET_LIMIT, MECH, "A swept divisor {o} falls below the verifier's 1e-12 floor: restate the law in scaled units so every swept term is O(1); keep the physics.", "TO_BLOCKED_FORMULATION", Stage.PROJECTION),
    "E_DIMENSIONAL_MISMATCH": Row(K.SYMBOL_OR_UNIT_ERROR, MECH, "{o}: declare the formula unit to match its expression; every term of a sum must carry one SI dimension.", "TO_BLOCKED_FORMULATION", Stage.PROJECTION),
    "ORACLE_DIMENSION_MISMATCH": Row(K.SYMBOL_OR_UNIT_ERROR, MECH, "Every term of a balance must carry the unknown's own unit.", "TO_BLOCKED_FORMULATION", Stage.PROJECTION),
    "NEWTON_CENTER_NOT_CONVERGED": Row(K.SOLVER_OR_BUDGET_LIMIT, MECH, "Scale the balance expression so its residual is O(1); same root, same unit.", stage=Stage.PROJECTION),
    "SI_OR_SEMANTIC_MISMATCH": Row(K.SYMBOL_OR_UNIT_ERROR, MECH, "Rename {o} in every entry: the verifier reserves the name.", stage=Stage.PROJECTION),
    "IDENTIFIABILITY_FAILED": Row(K.SCHEMA_OR_AST_ERROR, MECH, "Keep in `searched` only inputs the claimed quantity depends on.", stage=Stage.PROJECTION),
    "JCS_INTEGER_RANGE": Row(K.SCHEMA_OR_AST_ERROR, MECH, "A number in the form exceeds the exact integer range (2^53): write it in scientific notation as a decimal (1.0e16), or rescale the unit.", "TO_BLOCKED_FORMULATION", Stage.FALSUM_INPUT),
    "E_GAMED_CLAIM_DEMOTION": Row(K.SCHEMA_OR_AST_ERROR, MECH, "The claim was demoted as a restated definition: state the law as an explicit formula over the declared inputs and bound its output by a plain number; never alter the locked target.", "TO_BLOCKED_FORMULATION", Stage.PROJECTION),
    "E_NUMERIC_LITERAL_LOST": Row(K.SCHEMA_OR_AST_ERROR, MECH, "A numeric literal of the derivation was lost in projection: write every constant as a plain decimal or as a locked-constant symbol, and quote each number once.", "TO_BLOCKED_FORMULATION", Stage.PROJECTION),
    "PLANNING_VALIDATION_FAILED": Row(K.SCHEMA_OR_AST_ERROR, MECH, "The verifier rejected the form structure ({d}): use consistent units, list only used inputs as searched, and leave no free symbol; keep the physics.", "TO_BLOCKED_FORMULATION", Stage.FALSUM_INPUT),
    "TAUTOLOGICAL_TARGET": Row(K.SCHEMA_OR_AST_ERROR, MECH, "The claim is already entailed by the declared brackets: state a claim that depends on a searched input.", stage=Stage.PREFLIGHT),
    "L1_UNBOUND_PINNED_PARAMETER": Row(K.SYMBOL_OR_UNIT_ERROR, MECH, "Parameter {o} is pinned to an unlocked number: use a locked constant (exact name and value), a literal the lock states, or make it a searched input.", "TO_BLOCKED_FORMULATION", Stage.PREFLIGHT),
    "MODE_B_PROJECTION_FAILED": Row(K.SCHEMA_OR_AST_ERROR, MECH, "The structured form could not be projected ({d}): restate the same law as explicit formulas over declared inputs.", "TO_BLOCKED_FORMULATION", Stage.PROJECTION),
    "TOO_MANY_SLOTS": Row(K.SCHEMA_OR_AST_ERROR, MECH, "Keep one component to at most 20 symbols/terms and split the law.", "TO_BLOCKED_FORMULATION", Stage.PROJECTION),
    "MODE_A_UNAVAILABLE": Row(K.SOLVER_OR_BUDGET_LIMIT, MECH, "Prose verification is unavailable for this bottleneck now: use MODE_B_STRUCTURED only.", stage=Stage.PROJECTION),
    "PROPOSAL_UNTRANSLATABLE": Row(K.SCHEMA_OR_AST_ERROR, MECH, "{d}", "TO_BLOCKED_FORMULATION", Stage.PROJECTION),
    # --- B. FSM outcomes and the Falsum envelope
    "FALSUM_INPUT_REJECTED": Row(K.SCHEMA_OR_AST_ERROR, MECH, "The verifier cannot canonicalise this payload: {d}", "TO_BLOCKED_FORMULATION", Stage.FALSUM_INPUT),
    "CYCLE_TOKEN_CAP": Row(K.SOLVER_OR_BUDGET_LIMIT, MECH, "A per-cycle token cap was hit: propose a smaller claim.", stage=Stage.FALSUM_INPUT),
    "FALSUM_CYCLE_TOKEN_CAP": Row(K.SOLVER_OR_BUDGET_LIMIT, MECH, "A per-verification token cap was hit: propose a smaller, simpler claim.", stage=Stage.FALSUM_INPUT),
    "FALSUM_INCONCLUSIVE_UNVERIFIED": Row(K.SOLVER_OR_BUDGET_LIMIT, MECH, "Neither proved nor refuted ({d}): move the bound at least 2% away from the law's extremum, or split the box.", stage=Stage.FALSUM_VERDICT),
    "FALSUM_NEEDS_CLARIFICATION": Row(K.SCHEMA_OR_AST_ERROR, MECH, "The verifier asks: {d}. State it explicitly in the claim.", stage=Stage.FALSUM_VERDICT),
    "FALSUM_REFUSED_UNSUITABLE": Row(K.SCHEMA_OR_AST_ERROR, MECH, "Outside verifier capability: {d}", "TO_BLOCKED_FORMULATION", Stage.FALSUM_VERDICT),
    "FALSUM_COMPUTED_NO_CLAIM": Row(K.SCHEMA_OR_AST_ERROR, MECH, "No falsifiable claim was stated: end with ONE inequality against a plain number.", "TO_BLOCKED_FORMULATION", Stage.FALSUM_VERDICT),
    "FALSUM_REFUSED_IMPOSSIBLE": Row(K.SCHEMA_OR_AST_ERROR, MECH, "The claim is self-contradictory as stated: {d}", "TO_BLOCKED_FORMULATION", Stage.FALSUM_VERDICT),
    "REFUTATION_RECORDED": Row(K.SUBREGION_REFUTED, PHYS, "{d}", "TO_PARTIALLY_BOUNDED", Stage.FALSUM_VERDICT),
    "UPPER_BOUND_NOT_COMPOSABLE": Row(K.SCHEMA_OR_AST_ERROR, MECH, "The ceiling cannot be composed from the active laws: model the missing subsystem.", "TO_BLOCKED_FORMULATION", Stage.PREFLIGHT),
    "BOUND_FORM_PREFLIGHT_REJECTED": Row(K.SCHEMA_OR_AST_ERROR, MECH, "The ceiling cannot be composed from the active laws: model the missing subsystem.", "TO_BLOCKED_FORMULATION", Stage.PREFLIGHT),
    "ATTAINABILITY_NOT_COMPOSABLE": Row(K.SCHEMA_OR_AST_ERROR, MECH, "Target attainability cannot be composed from the active laws: model the missing subsystem.", "TO_BLOCKED_FORMULATION", Stage.PREFLIGHT),
    "DUPLICATE_PROPOSAL_FINGERPRINT": Row(K.REPEAT_NO_GAIN, MECH, "This exact structure was already tried: change the law, not the wording.", stage=Stage.SCHEMA, retry=False),
    "BLOCKED_BY_REFUTATION_WITNESS": Row(K.REPEAT_NO_GAIN, PHYS, "The certified counterexample {d} lies inside your box: exclude it or change the law.", stage=Stage.SCHEMA, retry=False),
    "INHERITED_REFUTATION": Row(K.REPEAT_NO_GAIN, PHYS, "A parent run refuted this claim family; re-verify only with a changed law.", stage=Stage.SCHEMA, retry=False),
    "INFEASIBILITY_NOT_PROVEN": Row(K.REPEAT_NO_GAIN, MECH, "The deterministic prover found no contradiction: model the open bottleneck.", stage=Stage.SCHEMA),
    "INFEASIBILITY_CERTIFIED": Row(K.PHYSICAL_LIMIT, PHYS, "A sealed infeasibility certificate exists.", "TO_PHYSICAL_LIMIT_CERTIFIED", Stage.COMMIT, False),
    "WIRING_UNRESOLVED": Row(K.SYMBOL_OR_UNIT_ERROR, MECH, "Bind {o} to exactly one valid source of the same SI dimension.", stage=Stage.GATE_L1),
    "RECONCILIATION_UNTRANSLATABLE": Row(K.SCHEMA_OR_AST_ERROR, MECH, "State SUPERSEDE_OLD, SPLIT_REGIME_DOMAIN or REJECT_CANDIDATE with a physical justification.", stage=Stage.GATE_L3),
    "CANDIDATE_SPLIT_REGIME_DOMAIN": Row(K.MODEL_CONFLICT, PHYS, "The new and the old law disagree on a regime: certify each on its own box.", stage=Stage.GATE_L3),
    "CANDIDATE_REJECT_CANDIDATE": Row(K.MODEL_CONFLICT, PHYS, "The new law was rejected against the certified one: choose a different mechanism.", stage=Stage.GATE_L3),
    "CANDIDATE_SUPERSEDE_OLD": Row(K.MODEL_CONFLICT, PHYS, "The new law supersedes the old one.", stage=Stage.GATE_L3),
    "ROLLBACK*": Row(K.SOLVER_OR_BUDGET_LIMIT, MECH, "The commit was rolled back ({d}): resubmit.", stage=Stage.GATE_L4),
    "CONSISTENCY_AUDIT_STALE": Row(K.SOLVER_OR_BUDGET_LIMIT, MECH, "The consistency audit went stale: resubmit.", stage=Stage.GATE_L4),
    # --- C. consistency gates
    "L1_UNBOUND_INPUT_PORT": Row(K.SYMBOL_OR_UNIT_ERROR, MECH, "Port {o} has no driver: bind it to a design variable, locked constant or certified output.", stage=Stage.GATE_L1),
    "L1_UNIT_DIMENSION_MISMATCH": Row(K.SYMBOL_OR_UNIT_ERROR, MECH, "Dimension mismatch at {o}: the source and destination SI dimensions must be identical.", "TO_BLOCKED_FORMULATION", Stage.GATE_L1),
    "L1_UNIT_SCALE_MISMATCH": Row(K.SYMBOL_OR_UNIT_ERROR, MECH, "Use the exact SI scale at {o}; declare the unit prefix explicitly.", "TO_BLOCKED_FORMULATION", Stage.GATE_L1),
    "L1_DUPLICATE_PORT_DRIVER": Row(K.SCHEMA_OR_AST_ERROR, MECH, "Exactly one driver per input port ({o}).", stage=Stage.GATE_L1),
    "L1_CONSTANT_DRIFT_CONFLICT": Row(K.SYMBOL_OR_UNIT_ERROR, MECH, "Use the locked value of {o} exactly.", stage=Stage.GATE_L1),
    "L1_UNBOUND_RHS_SYMBOL": Row(K.SYMBOL_OR_UNIT_ERROR, MECH, "Symbol {o} has no known unit: declare it as a constant or variable.", stage=Stage.GATE_L1),
    "L1_CANDIDATE_MISSING": Row(K.SCHEMA_OR_AST_ERROR, MECH, "Integrity: the candidate component is missing from the gate input.", stage=Stage.GATE_L1),
    "L1_SHBT_REGIME_CONFLICT": Row(K.SCOPE_ERROR, MECH, "The extension law's regime conflicts with the locked profile: restrict its box.", stage=Stage.GATE_L1),
    "L1_REJECTION_MEMORY": Row(K.SYMBOL_OR_UNIT_ERROR, MECH, "{d}", stage=Stage.GATE_L1),
    "L2_DISJOINT_VALIDITY_DOMAIN": Row(K.SUBREGION_REFUTED, PHYS, "The certified box of {o} does not meet the inputs the design can produce: certify over the needed range.", "TO_PARTIALLY_BOUNDED", Stage.GATE_L2),
    "L2_EMPTY_FEASIBLE_OVERLAP": Row(K.SUBREGION_REFUTED, PHYS, "No feasible overlap between {o} and its producers: certify over the range the design actually reaches.", "TO_PARTIALLY_BOUNDED", Stage.GATE_L2),
    "L2_CERTIFIED_COVERAGE_CONTRACTION": Row(K.SCOPE_ERROR, MECH, "Certify over the FULL union of the domain or supersede the restricting component.", stage=Stage.GATE_L2),
    "L3_DIFFERENTIAL_PARITY_FAILED": Row(K.SOLVER_OR_BUDGET_LIMIT, MECH, "The compiled model and the Python oracle disagree: use only supported operators.", "TO_BLOCKED_FORMULATION", Stage.GATE_L3),
    "L3_CROSS_MODEL_CONTRADICTION": Row(K.MODEL_CONFLICT, PHYS, "The new law contradicts a certified one: supersede, split the regime, or reject.", stage=Stage.GATE_L3),
    "L3_METRIC_DEFINITION_MISMATCH": Row(K.SYMBOL_OR_UNIT_ERROR, MECH, "The law differs from the locked metric definition {o}: match the definition (check a power-of-ten unit prefix).", "TO_BLOCKED_FORMULATION", Stage.GATE_L3),
    "L3_GOVERNING_EQUATION_MISMATCH": Row(K.SYMBOL_OR_UNIT_ERROR, MECH, "The law differs from the locked governing equation {o}: satisfy it identically.", "TO_BLOCKED_FORMULATION", Stage.GATE_L3),
    "L3_CONSERVATION_LAW_VIOLATED": Row(K.SUBREGION_REFUTED, PHYS, "The law violates a locked conservation law at its worst point: restrict its regime or change it.", "TO_PARTIALLY_BOUNDED", Stage.GATE_L3),
    "L3_MONOTONICITY_SIGN_VIOLATION": Row(K.SUBREGION_REFUTED, PHYS, "The law violates a locked monotonicity sign: restrict its regime or change it.", "TO_PARTIALLY_BOUNDED", Stage.GATE_L3),
    "L3_SHBT_NO_GO_VIOLATED": Row(K.SUBREGION_REFUTED, PHYS, "The extension law violates a no-go theorem: restrict its regime or change it.", "TO_PARTIALLY_BOUNDED", Stage.GATE_L3),
    "L4_FIDELITY_DOWNGRADE_FORBIDDEN": Row(K.SCOPE_ERROR, MECH, "A superseding component must keep fidelity tier >= the old one.", stage=Stage.GATE_L4),
    "L4_PORT_SUBSUMPTION_BROKEN": Row(K.SCOPE_ERROR, MECH, "A superseding component must keep every consumed port ({o}).", stage=Stage.GATE_L4),
    "L4_SUPERSEDED_COMPONENT_MISSING": Row(K.SCOPE_ERROR, MECH, "The superseded component is not active: name an active component id.", stage=Stage.GATE_L4),
    "L4_FEEDBACK_REPLACEABILITY_DEADLOCK": Row(K.SOLVER_OR_BUDGET_LIMIT, MECH, "The coupled loop does not converge from all probe starts: use a contractive form.", "TO_BLOCKED_FORMULATION", Stage.GATE_L4),
    "L4_SUPERSESSION_SUBGATE_FAILED": Row(K.SOLVER_OR_BUDGET_LIMIT, MECH, "A supersession sub-gate failed ({d}).", stage=Stage.GATE_L4),
}

_FALLBACK = Row(K.SOLVER_OR_BUDGET_LIMIT, MECH, "{d}", stage=Stage.SCHEMA)


def hint_id(kind: FailureKind | str, code: str, bottleneck_id: str, fingerprint: str) -> str:
    raw = f"{getattr(kind, 'value', kind)}|{code}|{bottleneck_id}|{fingerprint}"
    return hashlib.blake2b(raw.encode("utf-8"), digest_size=6).hexdigest()


def table_row(code: str) -> Row | None:
    """Row for an exact code, a `PREFIX*` row, or the base of a suffixed code such as `L4_PORT_SUBSUMPTION_BROKEN:dst.port`."""
    base = code.split(":", 1)[0]
    if base in TABLE:
        return TABLE[base]
    for key, row in TABLE.items():
        if key.endswith("*") and base.startswith(key[:-1]):
            return row
    return None


def is_mechanical(hint: StructuredFailureHint | None) -> bool:
    return hint is not None and hint.family == MECH


def _fmt(row: Row, offenders: Sequence[str], detail: str) -> str:
    d = " ".join(str(detail or "").split())
    text = row.directive.format(o=", ".join(str(x) for x in offenders[:4]) or "the offending entry", d=d[:180] or "see the failure code")
    return truncate_words(text, DIRECTIVE_MAX)


def _build(row: Row, code: str, *, cycle_id: int, bottleneck_id: str, offenders: Sequence[str] = (), detail: str = "",
           evidence: Mapping[str, Any] | None = None, forbids: Sequence[str] = (), stage: Stage | None = None,
           directive: str | None = None, kind: FailureKind | None = None, family: str | None = None,
           transition: str | None = None, permits_retry: bool | None = None,
           provenance: Mapping[str, str] | None = None) -> StructuredFailureHint:
    off = tuple(str(x)[:60] for x in offenders if str(x))[:6]
    fp = "|".join(off) + "|" + " ".join(str(detail).split())[:80]
    k = kind or row.kind
    return StructuredFailureHint(
        hint_id=hint_id(k, code, bottleneck_id, fp), cycle_id=cycle_id, bottleneck_id=bottleneck_id, kind=k,
        family=family or row.family, code=code[:80], stage=stage if stage is not None else row.stage, offenders=off,
        evidence={str(a): b for a, b in (evidence or {}).items()},
        directive=truncate_words(directive, DIRECTIVE_MAX) if directive else _fmt(row, off, detail),
        forbids=tuple(str(x) for x in forbids)[:6], permits_retry=row.retry if permits_retry is None else permits_retry,
        transition=transition or row.transition, provenance={str(a): str(b) for a, b in (provenance or {}).items()})


# ------------------------------------------------------------------------------------------------------- outcome codes
_GATE_PREFIXES = ("REJECTED_", "ROLLBACK_")


def from_outcome_code(outcome: str, detail: str = "", *, cycle_id: int, bottleneck_id: str, offenders: Sequence[str] = (),
                      evidence: Mapping[str, Any] | None = None) -> StructuredFailureHint:
    """Hint for any FSM outcome / gate code. Unknown codes fall back to `SOLVER_OR_BUDGET_LIMIT / MECHANICAL` with the existing
    clipped diagnostic summary as the directive, so the table can never silently reject a new code."""
    code = str(outcome or "NO_OUTCOME")
    if code.startswith("REJECTED_"):
        code = code[len("REJECTED_"):]
    base = code.split(":", 1)[0]
    if base == "L4_SUPERSESSION_SUBGATE_FAILED" and ":" in code:
        inner = code.split(":", 1)[1]
        return from_outcome_code(inner, detail, cycle_id=cycle_id, bottleneck_id=bottleneck_id, offenders=offenders,
                                 evidence=evidence)
    if base == "L4_PORT_SUBSUMPTION_BROKEN" and ":" in code:
        offenders = tuple(offenders) + (code.split(":", 1)[1],)
    row = table_row(code)
    if base != "JCS_INTEGER_RANGE" and ("outside exact IEEE-754" in detail or "JCS" in detail):
        return from_outcome_code("JCS_INTEGER_RANGE", detail, cycle_id=cycle_id, bottleneck_id=bottleneck_id,
                                 offenders=offenders, evidence=evidence)
    if base == "FALSUM_INCONCLUSIVE":   # a structural verifier code in the reason is formulation friction, not an unproven law
        for known in ("PLANNING_VALIDATION_FAILED", "IDENTIFIABILITY_FAILED", "TAUTOLOGICAL_TARGET"):
            if known in f"{detail} {code}":
                return from_outcome_code(known, detail, cycle_id=cycle_id, bottleneck_id=bottleneck_id, offenders=offenders,
                                         evidence=evidence)
    if row is None:
        row = _FALLBACK
    return _build(row, code, cycle_id=cycle_id, bottleneck_id=bottleneck_id, offenders=offenders, detail=detail,
                  evidence=evidence)


def from_proposal_rejection(message: str, *, cycle_id: int, bottleneck_id: str) -> StructuredFailureHint:
    """A proposal-contract rejection string is already a fixed template (<= 260 chars): it is the directive."""
    row = TABLE["PROPOSAL_CONTRACT"]
    return _build(row, "PROPOSAL_CONTRACT", cycle_id=cycle_id, bottleneck_id=bottleneck_id, detail=message, directive=message)


def from_projection_failure(exc: Any, *, cycle_id: int, bottleneck_id: str, expression: str = "") -> StructuredFailureHint:
    """Hint from a `TranslationFailed` (projection / Mode B -> A step): the verifier code and diagnosis travel in its payload."""
    payload = getattr(exc, "diagnostic_payload", {}) or {}
    code = str(payload.get("error_code") or getattr(exc, "code", "") or "")
    diagnosis = str(payload.get("diagnosis") or payload.get("prior_diagnosis") or "")
    text = f"{getattr(exc, 'error', '')} {getattr(exc, 'fingerprint', '')}"
    for known in ("INTERVAL_DEPENDENCY_OVERAPPROXIMATION", "DENOMINATOR_POLE"):
        if not diagnosis and known in text:
            diagnosis = known
    if not diagnosis and "domain-proven nonzero denominator" in text:
        diagnosis = "INTERVAL_DEPENDENCY_OVERAPPROXIMATION"   # the verifier's formal-division refusal: the denominator is not proven one-signed
    expr = expression or str(payload.get("expression") or "")
    if not expr:
        m = re.search(r"formulas\[\d+\]\.expr=(.+)$", str(getattr(exc, "fingerprint", "")))
        expr = m.group(1) if m else ""
    key = diagnosis or code
    if not key:
        for known in TABLE:
            if known in text and not known.endswith("*"):
                key = known
                break
    row = table_row(key) if key else None
    if diagnosis == "INTERVAL_DEPENDENCY_OVERAPPROXIMATION":
        row = TABLE["INTERVAL_DEPENDENCY_OVERAPPROXIMATION"]
        e = expr or "the denominator"
        directive = (f"Denominator `{e}` is strictly one-signed on sampled points but interval arithmetic encloses 0: rewrite it "
                     "as a sum of strictly positive terms (factor a^n-b^n, x_outer=x_inner+delta); keep box, units, physics.")
        return _build(row, "INTERVAL_DEPENDENCY_OVERAPPROXIMATION", cycle_id=cycle_id, bottleneck_id=bottleneck_id,
                      offenders=(e,), directive=directive, evidence={"diagnosis": diagnosis, "fingerprint": str(getattr(exc, "fingerprint", ""))[:120]},
                      stage=Stage.PROJECTION)
    if row is None:
        row = TABLE["MODE_B_PROJECTION_FAILED"] if getattr(exc, "step", "") == "PROJECT_TARGET_FORM" else TABLE["PROPOSAL_UNTRANSLATABLE"]
        key = key or ("MODE_B_PROJECTION_FAILED" if getattr(exc, "step", "") == "PROJECT_TARGET_FORM" else "PROPOSAL_UNTRANSLATABLE")
    off = [expr] if expr else []
    return _build(row, key or "PROPOSAL_UNTRANSLATABLE", cycle_id=cycle_id, bottleneck_id=bottleneck_id, offenders=off,
                  detail=str(getattr(exc, "error", ""))[:180], evidence={"code": code, "diagnosis": diagnosis},
                  stage=Stage.PROJECTION)


# ---------------------------------------------------------------------------------------------------- law-range probe
def law_range_probe(form: Mapping[str, Any] | None, *, extra_points: Sequence[Mapping[str, float]] = (),
                    max_points: int = 1024) -> dict[str, Any] | None:
    """Advisory zero-token sample of the claimed formula over the form's own box (`rhs_ast`/`eval_rhs_ast`: no exec/eval/sympify).

    Returns `{formula, min, max, argmin, argmax, points}` or None when the form is not an evaluable sweep. Never certifies: Falsum
    still decides. Samples strictly interior Latin-hypercube points plus the box corners and the supplied witness points."""
    if not isinstance(form, Mapping):
        return None
    try:
        searched = [(str(s["name"]), float(s["low"]), float(s["high"])) for s in form.get("searched") or ()]
        params = {str(p["name"]): float(p["value"]) for p in form.get("parameters") or () if "value" in p}
        formulas = [(str(f["name"]), rhs_ast(str(f["expr"]))) for f in form.get("formulas") or ()]
    except (KeyError, TypeError, ValueError, RhsError):
        return None
    if not searched or not formulas:
        return None
    claimed = None
    for c in form.get("conditions") or ():
        if isinstance(c, Mapping) and c.get("lhs"):
            claimed = str(c["lhs"])
            break
    claimed = claimed or formulas[-1][0]
    from ..sim.domain_sampler import interior_points

    n = max(8, min(max_points, 512))
    pts = [dict(zip((s[0] for s in searched), row)) for row in interior_points([(s[1], s[2]) for s in searched], n=n)]
    corners = 1 << min(len(searched), 6)
    for i in range(corners):
        pts.append({s[0]: (s[2] if (i >> j) & 1 else s[1]) for j, s in enumerate(searched[:6])} | {s[0]: s[1] for s in searched[6:]})
    pts += [dict(p) for p in extra_points]
    lo = hi = None
    argmin = argmax = None
    used = 0
    for p in pts:
        env: dict[str, float] = {**params, **{k: float(v) for k, v in p.items()}}
        try:
            for name, ast in formulas:
                env[name] = eval_rhs_ast(ast, env)
        except (RhsError, ValueError, ZeroDivisionError, OverflowError):
            continue
        v = env.get(claimed)
        if v is None or not math.isfinite(v):
            continue
        used += 1
        if lo is None or v < lo:
            lo, argmin = v, {k: float(x) for k, x in p.items()}
        if hi is None or v > hi:
            hi, argmax = v, {k: float(x) for k, x in p.items()}
    if lo is None or hi is None:
        return None
    return {"formula": claimed, "min": lo, "max": hi, "argmin": argmin, "argmax": argmax, "points": used}


# ----------------------------------------------------------------------------------------- Falsum envelope refutations
def _num(x: Any) -> str:
    try:
        return f"{float(x):.4g}"
    except (TypeError, ValueError):
        return str(x)


def from_envelope(env: Any, *, cycle_id: int, bottleneck_id: str, claim: str = "", form: Mapping[str, Any] | None = None,
                  entry_blake3: str | None = None, claim_role: str = "ENVELOPE", ceiling_claim: bool = False,
                  witness_objective: float | None = None) -> StructuredFailureHint:
    """Hint from a VERIFIED_FALSIFICATION envelope (rows 25-28) or an unproven verdict (rows 22-24).

    Reads the structured fields the translator populated and the control plane previously dropped: `proof_mode`, the witness
    margin interval, `enclosure_sound`, the MUS expressions, `gate_audit.failed_reason_codes` and `clarifying_questions`."""
    verdict = str(getattr(getattr(env, "verdict", ""), "value", getattr(env, "verdict", "")))
    mode = str(getattr(getattr(env, "proof_mode", ""), "value", getattr(env, "proof_mode", "")))
    prov = {"vault_run_id": str(getattr(env, "vault_run_id", "")), "vault_manifest_blake3": str(getattr(env, "vault_manifest_blake3", ""))}
    if entry_blake3:
        prov["entry_blake3"] = entry_blake3
    if verdict != "VERIFIED_FALSIFICATION":
        code = f"FALSUM_{verdict}"
        row = TABLE.get(code) or _FALLBACK
        detail = str(getattr(env, "reason_code", "") or "")
        if verdict == "NEEDS_CLARIFICATION":
            detail = "; ".join(getattr(env, "clarifying_questions", ()) or ())[:180] or detail
        failed = tuple(getattr(getattr(env, "gate_audit", None), "failed_reason_codes", ()) or ())
        ev = {"reason_code": detail[:80], "failed_gates": list(failed)[:6]}
        return _build(row, code, cycle_id=cycle_id, bottleneck_id=bottleneck_id, detail=detail or (failed[0] if failed else ""),
                      evidence=ev, stage=Stage.FALSUM_VERDICT, provenance=prov)
    wit = getattr(env, "counterexample_witness", None)
    point = dict(getattr(wit, "point", {}) or {}) if wit is not None else {}
    lo, hi = (getattr(wit, "evaluated_margin_lo", None), getattr(wit, "evaluated_margin_hi", None)) if wit is not None else (None, None)
    probe = law_range_probe(form, extra_points=[point] if point else ())
    whole = mode in ("MODE1_REFUTATION_Z3_UNSAT", "MODE2B_REFUTATION_INTERVAL_BB")
    mus = tuple(getattr(getattr(env, "z3_mus_core", None), "unsat_core_expressions", ()) or ())
    ev: dict[str, Any] = {"proof_mode": mode, "whole_box": whole, "witness": {k: float(v) for k, v in list(point.items())[:8]},
                          "margin_lo": lo, "margin_hi": hi, "enclosure_sound": bool(getattr(wit, "enclosure_sound", False)),
                          "mus": [m[:80] for m in mus[:4]]}
    if probe:
        ev["law_range"] = [probe["min"], probe["max"]]
    claim_txt = truncate_words(claim or "the claim", 70)
    wtxt = ", ".join(f"{k}={_num(v)}" for k, v in list(point.items())[:3]) or "a point of the box"
    rng = f" the law spans [{_num(probe['min'])}, {_num(probe['max'])}] on the box;" if probe else ""
    if ceiling_claim and witness_objective is not None:
        directive = (f"A feasible design reaches {_num(witness_objective)}: the ceiling is at least that. Retry with a bound >= "
                     f"{_num(witness_objective)} plus a small margin.")
        row = TABLE["REFUTATION_RECORDED"]
        return _build(row, "REFUTED_CEILING", cycle_id=cycle_id, bottleneck_id=bottleneck_id, offenders=[wtxt], evidence=ev,
                      directive=directive, stage=Stage.FALSUM_VERDICT, provenance=prov)
    if whole:
        directive = (f"`{claim_txt}` is provably false on the WHOLE box ({mode});{rng} a narrower box cannot rescue it. Change the "
                     "law or the claim: this mechanism is not enough." + (f" Contradiction: {mus[0][:60]}." if mus else ""))
    else:
        tight = _num(probe["max"]) if probe else None
        directive = (f"`{claim_txt}` is false at {wtxt} (margin {_num(lo)}..{_num(hi)});{rng} state a bound true everywhere"
                     + (f" (e.g. one beyond {tight})" if tight else "") + " or exclude that region. Do not resubmit this law on this box.")
    row = TABLE["REFUTATION_RECORDED"]
    return _build(row, "REFUTATION_" + mode, cycle_id=cycle_id, bottleneck_id=bottleneck_id, offenders=[wtxt], evidence=ev,
                  directive=directive, stage=Stage.FALSUM_VERDICT, provenance=prov,
                  forbids=(entry_blake3,) if entry_blake3 else ())


def from_block(code: str, *, cycle_id: int, bottleneck_id: str, detail: str = "", witness: Mapping[str, float] | None = None
               ) -> StructuredFailureHint:
    """Hint for a ledger `screen` block (`DUPLICATE_PROPOSAL_FINGERPRINT`, `BLOCKED_BY_REFUTATION_WITNESS`, `INHERITED_REFUTATION`)."""
    row = table_row(code) or _FALLBACK
    w = ", ".join(f"{k}={_num(v)}" for k, v in list((witness or {}).items())[:3])
    return _build(row, code, cycle_id=cycle_id, bottleneck_id=bottleneck_id, detail=w or detail, evidence={"witness": dict(witness or {})})
