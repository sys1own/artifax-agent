"""Line 1: Deterministic normalization (zero tokens, never alters user claim text/numbers)."""
from __future__ import annotations

from dataclasses import dataclass
import ast
import math
import re
from typing import Any
import unicodedata

from hypo_verify.ir.constants import NL_AUTOBIND_CONSTANTS
from hypo_verify.ir.provenance import (
    OUTPUT_SYMBOL_ROLES,
    _TEMPORAL_SCOPE,
    bind_obligation_provenance,
)
from hypo_verify.nl.autodeclare import autodeclare_equation_targets
from hypo_verify.nl.functional_spec import canonicalize_functional, plan_point_horizon
from hypo_verify.nl.quote_anchor import reanchor_quote
from hypo_verify.nl.contracts import (
    IntentAssumption,
    IntentBlueprint,
    IntentClaim,
    IntentEquation,
    IntentFunctional,
    IntentSymbol,
)

_PLAIN_SQRT_RE = re.compile(
    r"^\s*(?:(?:safe_)?sqrt\(\s*(?P<y>[A-Za-z_][A-Za-z0-9_]*)\s*\)|(?P<y2>[A-Za-z_][A-Za-z0-9_]*)\s*\^\s*(?:\(\s*1\s*/\s*2\s*\)|0\.5))\s*$"
)
_LONE_EQ_RE = re.compile(r"(?<![<>=!])=(?!=)")
_IDENT_SCAN_RE = re.compile(r"\b([A-Za-z][A-Za-z0-9_]*)\b")
_CONFIG_SYMS = frozenset({
    "n_steps", "steps", "min_steps", "max_step_size", "dt", "rtol", "rel_tol",
    "atol", "abs_tol", "mc_samples", "replicates", "seed", "grid_points",
    "confidence_alpha", "max_iterations", "max_iter",
})
_SIMPLE_CMP_RE = re.compile(
    r"^\s*([A-Za-z][A-Za-z0-9_]*)\s*(<=|>=|<|>|==)\s*(.+?)\s*$"
)
_REVERSE_CMP_RE = re.compile(
    r"^\s*([+\-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+\-]?\d+)?)\s*(<=|>=|<|>|==)\s*([A-Za-z][A-Za-z0-9_]*)\s*$"
)
_FLIP_OP = {"<": ">", "<=": ">=", ">": "<", ">=": "<=", "==": "=="}


@dataclass(frozen=True)
class NormalizationResult:
    blueprint: IntentBlueprint
    advisories: tuple[str, ...]
    # Maps claim_id -> (original_state, synthesized_functional_id) for lowering without mutating claim text
    temporal_functional_bindings: dict[str, tuple[str, str]]
    ledger_notes: tuple[str, ...]


_MULTI_REF_SPLIT = re.compile(r"\s*(?:[,;|/\n]|\s+and\s+|\s+&\s+)\s*", re.IGNORECASE)


def _restates_builtin(symbol: dict) -> bool:
    """A declared ``pi`` / ``e`` / ``e_euler`` that only repeats the constant. A quantity that reuses the name for something
    else (``e = 1.6e-19 C``, an eccentricity) has another unit or value and is kept."""
    value = {"pi": math.pi, "e": math.e, "e_euler": math.e}.get(symbol.get("name"))
    if value is None or symbol.get("role") != "constant":
        return False
    if str(symbol.get("unit") or "").strip() not in ("", "1", "dimensionless"):
        return False
    text = str(symbol.get("value_expr") or "").strip()
    if text in ("", symbol.get("name"), "e_euler", "pi"):
        return True
    try:
        return abs(float(text) - value) <= 1e-9
    except ValueError:
        return False


def _reads_pointwise(functional, items) -> bool:
    """Whether every hypothesis keeps its meaning when a static model's ``max`` / ``min`` is read point by point:
    ``max <= c`` is "every point <= c" and ``max >= c`` is "some point >= c" (dually for ``min``). Any other reading, such
    as ``forall`` over ``max >= c`` or a difference of two extrema, would judge a different statement."""
    if functional.op == "final":
        return True
    word = re.compile(rf"\b{re.escape(functional.id)}\b")
    for item in items:
        if item.role != "HYPOTHESIS_CLAIM" or not word.search(item.predicate_expr):
            continue
        try:
            node = ast.parse(item.predicate_expr.replace("^", "**"), mode="eval").body
        except SyntaxError:
            return False
        if not (isinstance(node, ast.Compare) and len(node.ops) == 1
                and isinstance(node.ops[0], (ast.Lt, ast.LtE, ast.Gt, ast.GtE))):
            return False
        sides = [node.left, node.comparators[0]]
        at = [i for i, side in enumerate(sides) if isinstance(side, ast.Name) and side.id == functional.id]
        if len(at) != 1 or word.search(ast.unparse(sides[1 - at[0]])):
            return False
        upper_bound = isinstance(node.ops[0], (ast.Lt, ast.LtE)) == (at[0] == 0)
        favourable = upper_bound == (functional.op == "max")
        allowed = ("forall_domain", "point_eval", "none") if favourable else ("exists_domain",)
        if item.quantifier not in allowed:
            return False
    return True


def _split_multi_refs(ref: str) -> list[str]:
    """Split one ``symbol_or_eq_ref`` that names several targets (separated by ``,`` ``;`` ``|`` ``/`` ``and`` ``&``).

    Models routinely pack several targets into the single-string wire field; each target then gets its own entry.
    """
    return [part.strip() for part in _MULTI_REF_SPLIT.split(ref or "") if part.strip()]


_COLLECTIVE_EQ_RE = re.compile(r"^(?:all|every|each)(?:\s+of)?(?:\s+the)?\s+(?:governing\s+|model\s+)?(?:equations?|eqs?|relations)$", re.I)
_COLLECTIVE_SYM_RE = re.compile(r"^(?:all|every|each)(?:\s+of)?(?:\s+the)?\s+(?:model\s+)?(?:symbols?|variables?|parameters?|constants?|quantities)$", re.I)


def _expand_collective_ref(ref: str, equation_ids: list[str], symbol_names: list[str]) -> list[str]:
    """Resolve a collective reference ("all equations", "every parameter") to the concrete ids it stands for."""
    text = " ".join((ref or "").split())
    if _COLLECTIVE_EQ_RE.match(text):
        return list(equation_ids)
    if _COLLECTIVE_SYM_RE.match(text):
        return list(symbol_names)
    return [text] if text else []


def _strip_stray_dollars(s: str) -> str:
    return unicodedata.normalize("NFC", s).replace("$", "").strip()


_CONJ_CMP_RE = re.compile(
    r"^\s*\(?\s*([A-Za-z][A-Za-z0-9_]*)\s*(<=|>=|<|>)\s*([+\-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+\-]?\d+)?)\s*\)?\s*$"
)


def _strip_domain_conjuncts(predicate: str, symbols: list[IntentSymbol]) -> str | None:
    """``predicate`` without top-level ``and`` conjuncts implied by a symbol's declared [domain_low, domain_high]; None if unchanged."""
    parts = re.split(r"\s+and\s+", predicate.strip())
    if len(parts) < 2 or " or " in predicate or "not " in predicate:
        return None
    box: dict[str, tuple[float, float]] = {}
    for sym_ in symbols:
        try:
            lo, hi = float(sym_.domain_low), float(sym_.domain_high)
        except ValueError:
            continue
        if sym_.role in ("parameter", "state", "constant", "independent", "input_signal"):
            box[sym_.name] = (lo, hi)
    kept: list[str] = []
    for part in parts:
        m = _CONJ_CMP_RE.match(part)
        if m and m.group(1) in box:
            lo, hi = box[m.group(1)]
            op, t = m.group(2), float(m.group(3))
            if (op == ">" and lo > t) or (op == ">=" and lo >= t) or (op == "<" and hi < t) or (op == "<=" and hi <= t):
                continue
        kept.append(part)
    if not kept or len(kept) == len(parts):
        return None
    return " and ".join(kept)



def normalize_blueprint(
    blueprint: IntentBlueprint,
    *,
    user_prompt: str,
) -> NormalizationResult:
    """Apply deterministic Line 1 normalizations without mutating any user claim literal."""
    prompt_nfc = unicodedata.normalize("NFC", user_prompt or "")
    advisories: list[str] = []
    ledger_notes: list[str] = []
    temporal_bindings: dict[str, tuple[str, str]] = {}

    # 1. NFC & strip stray `$` from units and non-claim expressions
    def _normalize_sym(s: IntentSymbol) -> IntentSymbol:
        d_lo = _strip_stray_dollars(s.domain_low)
        d_hi = _strip_stray_dollars(s.domain_high)
        pos = s.positivity
        # Derived output_metric symbols are computed by equations, never independent input domains;
        # LLM-guessed output ranges in domain_low/domain_high would falsely make claims tautological.
        if s.role == "output_metric":
            d_lo = ""
            d_hi = ""
        # Real LLMs frequently express non-negativity as domain_low="0", domain_high="".
        # Normalize that into positivity="nonnegative"/"positive" on non-parameters in Research
        if s.role != "parameter" and d_lo and not d_hi:
            try:
                v_lo = float(d_lo)
                if v_lo == 0.0:
                    if pos == "unspecified":
                        pos = "nonnegative"
                    d_lo = ""
                elif v_lo > 0.0:
                    if pos == "unspecified":
                        pos = "positive"
                    d_lo = ""
            except ValueError:
                pass
        return s.model_copy(
            update={
                "unit": _strip_stray_dollars(s.unit) or "1",
                "value_expr": _strip_stray_dollars(s.value_expr),
                "domain_low": d_lo,
                "domain_high": d_hi,
                "positivity": pos,
            }
        )

    symbols = [_normalize_sym(s) for s in blueprint.symbols]
    equations = [
        e.model_copy(
            update={
                "lhs": _strip_stray_dollars(e.lhs),
                "rhs": _strip_stray_dollars(e.rhs),
                "regime_condition": _strip_stray_dollars(e.regime_condition),
            }
        )
        for e in blueprint.equations
    ]
    assumptions = list(blueprint.assumptions_ledger)
    existing_asm_ids = {a.id for a in assumptions}

    # 2. Constant auto-binding (Section 5.1: ONLY unambiguous NL_AUTOBIND_CONSTANTS)
    declared_names = {s.name for s in symbols}
    referenced_names: set[str] = set()
    for eq in equations:
        referenced_names.update(_IDENT_SCAN_RE.findall(eq.rhs))
        if eq.regime_condition:
            referenced_names.update(_IDENT_SCAN_RE.findall(eq.regime_condition))
    for fam in blueprint.families:
        referenced_names.update(_IDENT_SCAN_RE.findall(fam.rhs_expr))

    for cname in sorted(referenced_names & set(NL_AUTOBIND_CONSTANTS)):
        if cname not in declared_names:
            val, unit_lbl, _ = NL_AUTOBIND_CONSTANTS[cname]
            symbols.append(
                IntentSymbol(
                    name=cname,
                    role="constant",
                    unit=unit_lbl,
                    value_expr=repr(val),
                    domain_low="",
                    domain_high="",
                    positivity="positive" if val > 0 else "unspecified",
                    discrete_values=[],
                    provenance="literature_standard",
                    description=f"Auto-bound CODATA 2018 SI constant {cname}",
                )
            )
            declared_names.add(cname)
            asm_id = f"asm_auto_{cname}"
            if asm_id not in existing_asm_ids:
                assumptions.append(
                    IntentAssumption(
                        id=asm_id,
                        symbol_or_eq_ref=cname,
                        assumption_text=f"Auto-bound standard CODATA 2018 constant {cname} = {val} {unit_lbl}",
                        justification="COMPILER_NL",
                    )
                )
                existing_asm_ids.add(asm_id)
            ledger_notes.append(f"auto_bound_constant:{cname}")

    # 2b. Ensure declared CODATA constants with literature_standard provenance have a ledger entry
    existing_ledger_refs = {a.symbol_or_eq_ref for a in assumptions}
    for s in symbols:
        if (
            s.name in NL_AUTOBIND_CONSTANTS
            and s.provenance == "literature_standard"
            and s.name not in existing_ledger_refs
        ):
            val, unit_lbl, _ = NL_AUTOBIND_CONSTANTS[s.name]
            asm_id = f"asm_codata_{s.name}"
            suffix = 2
            while asm_id in existing_asm_ids:
                asm_id = f"asm_codata_{s.name}_{suffix}"
                suffix += 1
            assumptions.append(
                IntentAssumption(
                    id=asm_id,
                    symbol_or_eq_ref=s.name,
                    assumption_text=f"Standard CODATA 2018 constant {s.name} = {val} {unit_lbl}",
                    justification="COMPILER_NL",
                )
            )
            existing_asm_ids.add(asm_id)
            existing_ledger_refs.add(s.name)
            ledger_notes.append(f"codata_ledger_entry:{s.name}")
        elif (
            s.provenance in ("literature_standard", "assumed_default")
            and s.name not in existing_ledger_refs
            and len(s.description.strip()) > len(s.name) + 8
        ):
            asm_id = f"asm_doc_{s.name}"
            suffix = 2
            while asm_id in existing_asm_ids:
                asm_id = f"asm_doc_{s.name}_{suffix}"
                suffix += 1
            assumptions.append(
                IntentAssumption(
                    id=asm_id,
                    symbol_or_eq_ref=s.name,
                    assumption_text=s.description.strip(),
                    justification=f"{s.provenance} (documented on symbol)",
                )
            )
            existing_asm_ids.add(asm_id)
            existing_ledger_refs.add(s.name)
            ledger_notes.append(f"promoted_symbol_doc_ledger:{s.name}")

    # An equation target the model never declared (P_in = ... with no symbol P_in) is declared from its own equation.
    symbols, assumptions, autodeclared = autodeclare_equation_targets(
        symbols, equations, assumptions, independent_var=blueprint.independent_var)
    ledger_notes.extend(autodeclared)

    sym_roles = {s.name: s.role for s in symbols}
    state_names = {s.name for s in symbols if s.role == "state"}
    func_ids = {f.id for f in blueprint.functionals}
    functionals = list(blueprint.functionals)

    # Collect definitional equation text for syntactic identity check
    def_eq_pairs: set[tuple[str, str]] = set()
    for eq in equations:
        if eq.form == "algebraic_explicit" and not eq.regime_condition:
            lhs_c = re.sub(r"\s+", "", eq.lhs)
            rhs_c = re.sub(r"\s+", "", eq.rhs)
            def_eq_pairs.add((lhs_c, rhs_c))

    # 3 & 4. Role guard & syntactic re-routing
    new_items: list[IntentClaim] = []
    for item in blueprint.intent_items:
        # A quote rendered out of the prompt's LaTeX ("T ∈ [300, 550] K", "d(P_out - P_in)/dT > 0") is re-anchored onto the exact
        # prompt text it denotes; a quote that is not in the prompt (modulo notation) is left alone and fails fidelity as before.
        if item.source_quote and item.source_quote not in prompt_nfc:
            anchored = reanchor_quote(prompt_nfc, item.source_quote)
            if anchored:
                item = item.model_copy(update={"source_quote": anchored})
                ledger_notes.append(f"reanchored_quote:{item.id}")
        pred_ids = set(_IDENT_SCAN_RE.findall(item.predicate_expr))
        has_cmp = any(op in item.predicate_expr for op in ("<=", ">=", "<", ">", "=="))

        # Rule 2b: a claim conjunct that only restates a declared symbol domain ("T >= 300 and T <= 550" for T in [300, 550]) is
        # entailed by the model's own box. It carries no threshold of the user's claim and its numbers belong to the domain
        # sentence, so it is stripped while at least one real conjunct remains (the claim's meaning is unchanged).
        if item.role == "HYPOTHESIS_CLAIM":
            stripped = _strip_domain_conjuncts(item.predicate_expr, symbols)
            if stripped is not None:
                ledger_notes.append(f"stripped_domain_conjunct:{item.id}")
                item = item.model_copy(update={"predicate_expr": stripped})
                pred_ids = set(_IDENT_SCAN_RE.findall(item.predicate_expr))
                has_cmp = any(op in item.predicate_expr for op in ("<=", ">=", "<", ">", "=="))

        # Rule 3: Output symbol comparison cannot be OPERATING_DOMAIN or SIMULATION_CONFIG
        if item.role in ("OPERATING_DOMAIN", "SIMULATION_CONFIG") and has_cmp:
            touches_output = any(sym_roles.get(n) in OUTPUT_SYMBOL_ROLES or n in func_ids for n in pred_ids)
            if touches_output:
                probe = bind_obligation_provenance(
                    prompt_nfc,
                    {
                        "id": item.id,
                        "expression": item.predicate_expr,
                        "provenance": {
                            "origin": "USER_PROMPT",
                            "quote": item.source_quote,
                            "thresholds": [],
                        },
                    },
                    question_kind=blueprint.question_kind,
                )
                if probe["obligation_class"] == "HYPOTHESIS_TARGET":
                    item = item.model_copy(update={"role": "HYPOTHESIS_CLAIM"})
                    ledger_notes.append(f"role_escalated_hypothesis:{item.id}")
                else:
                    item = item.model_copy(update={"role": "REQUESTED_QUANTITY"})
                    advisories.append(f"Output comparison {item.id} lacked verbatim claim quote; routed to REQUESTED_QUANTITY.")
                    ledger_notes.append(f"role_escalated_requested:{item.id}")

        # Rule 4: Re-route out of HYPOTHESIS_CLAIM only when syntactically pure config or definitional identity
        if item.role == "HYPOTHESIS_CLAIM":
            if pred_ids and all(n.lower() in _CONFIG_SYMS for n in pred_ids):
                cfg_key = item.config_key if item.config_key != "none" else "min_steps"
                item = item.model_copy(update={"role": "SIMULATION_CONFIG", "config_key": cfg_key})
                ledger_notes.append(f"rerouted_config:{item.id}")
            elif "==" in item.predicate_expr:
                parts = item.predicate_expr.split("==", 1)
                lhs_c = re.sub(r"\s+", "", parts[0])
                rhs_c = re.sub(r"\s+", "", parts[1])
                if (lhs_c, rhs_c) in def_eq_pairs or (rhs_c, lhs_c) in def_eq_pairs:
                    item = item.model_copy(update={"role": "DEFINITIONAL_IDENTITY"})
                    ledger_notes.append(f"rerouted_identity:{item.id}")

        # Rule 5: Temporal binding for HYPOTHESIS_CLAIM on a bare state
        if item.role == "HYPOTHESIS_CLAIM":
            is_temporal = (
                item.time_scope in ("always", "eventually")
                or _TEMPORAL_SCOPE.search(item.source_quote or "") is not None
            )
            if is_temporal and not (pred_ids & func_ids):
                m_fwd = _SIMPLE_CMP_RE.match(item.predicate_expr)
                m_rev = _REVERSE_CMP_RE.match(item.predicate_expr)
                target_state: str | None = None
                cmp_op: str | None = None
                if m_fwd and m_fwd.group(1) in state_names:
                    target_state, cmp_op = m_fwd.group(1), m_fwd.group(2)
                elif m_rev and m_rev.group(3) in state_names:
                    target_state, cmp_op = m_rev.group(3), _FLIP_OP[m_rev.group(2)]
                if target_state and cmp_op in (">=", ">", "<=", "<"):
                    # always + >=/> => min; always + <=/< => max; eventually => opposite
                    want_min = cmp_op in (">=", ">")
                    if item.time_scope == "eventually":
                        want_min = not want_min
                    op_name = "min" if want_min else "max"
                    # Reuse existing matching functional or synthesize a new one
                    existing_fn = next(
                        (f for f in functionals if f.target == target_state and f.op == op_name and not f.window_low and not f.window_high),
                        None,
                    )
                    if existing_fn is not None:
                        fn_id = existing_fn.id
                    else:
                        base_id = f"{target_state}_{op_name}"
                        fn_id = base_id
                        suffix = 1
                        while fn_id in declared_names or fn_id in func_ids:
                            fn_id = f"{base_id}_{suffix}"
                            suffix += 1
                        functionals.append(
                            IntentFunctional(
                                id=fn_id,
                                op=op_name,
                                target=target_state,
                                window_low="",
                                window_high="",
                            )
                        )
                        func_ids.add(fn_id)
                        ledger_notes.append(f"synthesized_temporal_functional:{fn_id}")
                    temporal_bindings[item.id] = (target_state, fn_id)

        new_items.append(item)

    # Normalize full-horizon functional windows (e.g. window_low="0", window_high="5" matching horizon [0, 5])
    def _num_eq(a: str, b: str) -> bool:
        try:
            return bool(a.strip()) and bool(b.strip()) and float(a) == float(b)
        except ValueError:
            return False

    h_lo_s = blueprint.horizon_low.strip()
    h_hi_s = blueprint.horizon_high.strip()
    norm_functionals: list[IntentFunctional] = []
    for fn in functionals:
        if (
            fn.op in ("min", "max", "final", "initial")
            and _num_eq(fn.window_low, h_lo_s)
            and _num_eq(fn.window_high, h_hi_s)
        ):
            norm_functionals.append(fn.model_copy(update={"window_low": "", "window_high": ""}))
        else:
            norm_functionals.append(fn)
    functionals = norm_functionals

    # Drop trajectory-reduction functionals on purely algebraic models (no ODEs, no PDE families)
    # and rewrite any claim/predicate references from fn.id (e.g. eta_min) to fn.target (eta).
    has_dynamic_states = any(e.form == "ode" for e in equations) or bool(blueprint.families)
    if not has_dynamic_states and functionals:
        fn_remap: dict[str, str] = {}
        kept_funcs: list[IntentFunctional] = []
        for fn in functionals:
            if (fn.op in ("min", "max", "final") and not (fn.window_low.strip() or fn.window_high.strip())
                    and _reads_pointwise(fn, new_items)):
                fn_remap[fn.id] = fn.target
            else:
                kept_funcs.append(fn)
        if fn_remap:
            functionals = kept_funcs
            remapped_items: list[IntentClaim] = []
            for item in new_items:
                expr = item.predicate_expr
                for old_id, tgt in fn_remap.items():
                    expr = re.sub(rf"\b{re.escape(old_id)}\b", tgt, expr)
                remapped_items.append(
                    item if expr == item.predicate_expr else item.model_copy(update={"predicate_expr": expr})
                )
            new_items = remapped_items
            assumptions = [a for a in assumptions if a.symbol_or_eq_ref not in fn_remap]
            ledger_notes.append(f"elided_algebraic_trajectory_functionals:{','.join(sorted(fn_remap))}")
    norm_functionals = functionals
    # Orthogonal point/interval semantics: a point query at t0 before the horizon end integrates exactly to t0, and a
    # window that only restates the horizon end is not an interval.
    horizon_high_out = blueprint.horizon_high
    planned = plan_point_horizon(norm_functionals, h_lo_s, h_hi_s)
    if planned is not None:
        h_hi_s, pnote = planned[0], planned[1]
        horizon_high_out = h_hi_s
        ledger_notes.append(pnote)
        advisories.append(f"Point query: {pnote.split(':', 1)[1]}")
    canon_functionals: list[IntentFunctional] = []
    for fn in norm_functionals:
        fn2, fnote = canonicalize_functional(fn, (h_lo_s, h_hi_s))
        if fnote:
            ledger_notes.append(fnote)
            advisories.append(f"Functional window normalized: {fnote.split(':', 1)[1]}")
        canon_functionals.append(fn2)
    functionals = canon_functionals

    # Expand multi-target assumptions_ledger refs ("T_env, k", "eq_a; eq_b", "R_1 and R_2") losslessly
    expanded_assumptions: list[IntentAssumption] = []
    seen_asm_ids: set[str] = set()
    for a in assumptions:
        parts = [q for part in _split_multi_refs(a.symbol_or_eq_ref)
                 for q in _expand_collective_ref(part, [e.id for e in equations], [x.name for x in symbols])]
        if len(parts) <= 1:
            aid = a.id
            suffix = 2
            while aid in seen_asm_ids:
                aid = f"{a.id}_{suffix}"
                suffix += 1
            seen_asm_ids.add(aid)
            expanded_assumptions.append(a if aid == a.id else a.model_copy(update={"id": aid}))
        else:
            for idx, part in enumerate(parts, 1):
                aid = f"{a.id}_{idx}"
                suffix = 2
                while aid in seen_asm_ids:
                    aid = f"{a.id}_{idx}_{suffix}"
                    suffix += 1
                seen_asm_ids.add(aid)
                expanded_assumptions.append(a.model_copy(update={"id": aid, "symbol_or_eq_ref": part}))
            ledger_notes.append(f"expanded_multi_ref_assumption:{a.id}")
    assumptions = expanded_assumptions

    # Drop redundant unconditional algebraic_explicit equation when an unconditional
    # ode or discrete_recurrence already defines the same state symbol
    uncond_dyn_lhs: set[str] = set()
    for e in equations:
        if e.regime_condition.strip():
            continue
        if e.form == "ode":
            m_ode = re.match(r"^d\(([A-Za-z][A-Za-z0-9_]*)\)/d[A-Za-z][A-Za-z0-9_]*$", e.lhs.strip())
            if m_ode:
                uncond_dyn_lhs.add(m_ode.group(1))
        elif e.form == "discrete_recurrence":
            m_rec = re.match(r"^([A-Za-z][A-Za-z0-9_]*)\[", e.lhs.strip())
            if m_rec:
                uncond_dyn_lhs.add(m_rec.group(1))
    if uncond_dyn_lhs:
        filtered_eqs: list[IntentEquation] = []
        dropped_eq_ids: set[str] = set()
        for e in equations:
            if (
                e.form == "algebraic_explicit"
                and not e.regime_condition.strip()
                and e.lhs.strip() in uncond_dyn_lhs
            ):
                dropped_eq_ids.add(e.id)
                ledger_notes.append(f"dropped_redundant_analytic_duplicate:{e.id}")
                continue
            filtered_eqs.append(e)
        equations = filtered_eqs
        if dropped_eq_ids:
            assumptions = [a for a in assumptions if a.symbol_or_eq_ref not in dropped_eq_ids]

    # Deduplicate identical unconditional algebraic_explicit equations (same lhs & whitespace-normalized rhs)
    seen_alg_pairs: set[tuple[str, str]] = set()
    dedup_eqs: list[IntentEquation] = []
    dropped_dup_ids: set[str] = set()
    for e in equations:
        if e.form == "algebraic_explicit" and not e.regime_condition.strip():
            key = (e.lhs.strip(), re.sub(r"\s+", "", e.rhs))
            if key in seen_alg_pairs:
                dropped_dup_ids.add(e.id)
                ledger_notes.append(f"deduplicated_identical_equation:{e.id}")
                continue
            seen_alg_pairs.add(key)
        dedup_eqs.append(e)
    equations = dedup_eqs
    if dropped_dup_ids:
        assumptions = [a for a in assumptions if a.symbol_or_eq_ref not in dropped_dup_ids]

    # Conservation-pool completion: if N-1 members of a pool have unconditional ODEs and 1 member
    # has no defining equation, derive its exact conservation-implied ODE (or algebraic closure).
    defined_lhs: set[str] = set()
    ode_rhs_by_state: dict[str, str] = {}
    for e in equations:
        lhs_s = e.lhs.strip()
        if e.form == "ode":
            m_ode = re.match(r"^d\(([A-Za-z][A-Za-z0-9_]*)\)/d([A-Za-z][A-Za-z0-9_]*)$", lhs_s)
            if m_ode:
                defined_lhs.add(m_ode.group(1))
                if not e.regime_condition.strip():
                    ode_rhs_by_state[m_ode.group(1)] = e.rhs
        elif e.form == "discrete_recurrence":
            m_rec = re.match(r"^([A-Za-z][A-Za-z0-9_]*)\[", lhs_s)
            if m_rec:
                defined_lhs.add(m_rec.group(1))
        elif e.form in ("implicit_residual", "fixed_point_map") and e.solve_for.strip():
            defined_lhs.add(e.solve_for.strip())
        elif lhs_s:
            defined_lhs.add(lhs_s)
    for fam in blueprint.families:
        defined_lhs.add(fam.state_name)

    indep_name = blueprint.independent_var.strip() or "t"
    existing_eq_ids = {e.id for e in equations}
    sym_role_map = {s.name: s.role for s in symbols}
    for pool in blueprint.conservation_pools:
        if len(pool.members) != len(pool.coefficients) or len(pool.members) < 2:
            continue
        missing = [m for m in pool.members if m not in defined_lhs]
        if len(missing) != 1:
            continue
        m_name = missing[0]
        others = [(m, c) for m, c in zip(pool.members, pool.coefficients) if m != m_name]
        c_m = dict(zip(pool.members, pool.coefficients))[m_name]
        if sym_role_map.get(m_name) == "state" and all(m in ode_rhs_by_state for m, _ in others):
            terms = [f"({c}) * ({ode_rhs_by_state[m]})" for m, c in others]
            rhs_expr = f"-({' + '.join(terms)}) / ({c_m})" if c_m.strip() not in ("1", "1.0") else f"-({' + '.join(terms)})"
            eq_id = f"eq_d{m_name}_conserved"
            suffix = 2
            while eq_id in existing_eq_ids:
                eq_id = f"eq_d{m_name}_conserved_{suffix}"
                suffix += 1
            equations.append(
                IntentEquation(
                    id=eq_id,
                    form="ode",
                    lhs=f"d({m_name})/d{indep_name}",
                    rhs=rhs_expr,
                    solve_for="",
                    regime_condition="",
                    provenance="derived",
                )
            )
            existing_eq_ids.add(eq_id)
            defined_lhs.add(m_name)
            ledger_notes.append(f"derived_conserved_ode:{m_name}")
        elif sym_role_map.get(m_name) in ("auxiliary", "output_metric"):
            terms = [f"({c}) * {m}" for m, c in others]
            rhs_expr = f"(({pool.total_expr}) - ({' + '.join(terms)})) / ({c_m})" if c_m.strip() not in ("1", "1.0") else f"({pool.total_expr}) - ({' + '.join(terms)})"
            eq_id = f"eq_{m_name}_conserved"
            suffix = 2
            while eq_id in existing_eq_ids:
                eq_id = f"eq_{m_name}_conserved_{suffix}"
                suffix += 1
            equations.append(
                IntentEquation(
                    id=eq_id,
                    form="algebraic_explicit",
                    lhs=m_name,
                    rhs=rhs_expr,
                    solve_for="",
                    regime_condition="",
                    provenance="derived",
                )
            )
            existing_eq_ids.add(eq_id)
            defined_lhs.add(m_name)
            ledger_notes.append(f"derived_conserved_alg:{m_name}")

    # Promote value-bearing auxiliary/output_metric/input_signal symbols with no defining equation to parameter/constant
    # (a fixed source voltage the prompt calls an "input" is a prescribed constant, not an unknown)
    promoted_syms: list[IntentSymbol] = []
    for s in symbols:
        if (
            s.role in ("auxiliary", "output_metric", "input_signal")
            and s.name not in defined_lhs
            and (s.value_expr.strip() or (s.domain_low.strip() and s.domain_high.strip()))
        ):
            new_role = "parameter" if (s.domain_low.strip() and s.domain_high.strip()) else "constant"
            promoted_syms.append(s.model_copy(update={"role": new_role}))
            ledger_notes.append(f"promoted_valued_symbol:{s.name}->{new_role}")
        else:
            promoted_syms.append(s)
    symbols = promoted_syms

    # In purely algebraic models (no ODE, no PDE families, no discrete recurrence), a bounded
    # symbol tagged role="independent" (e.g. swept current I in [0.5, 5.0]) is a swept parameter.
    has_time_or_step = (
        any(e.form in ("ode", "discrete_recurrence") for e in equations)
        or bool(blueprint.families)
    )
    indep_var_out = blueprint.independent_var
    if not has_time_or_step:
        alg_syms: list[IntentSymbol] = []
        for s in symbols:
            if s.role == "independent" and s.domain_low.strip() and s.domain_high.strip():
                alg_syms.append(s.model_copy(update={"role": "parameter"}))
                if indep_var_out == s.name:
                    indep_var_out = ""
                ledger_notes.append(f"promoted_algebraic_independent_to_parameter:{s.name}")
            else:
                alg_syms.append(s)
        symbols = alg_syms

    # A bare `=` inside a regime guard is the model's slip for `==` (guards are boolean expressions).
    equations = [
        e.model_copy(update={"regime_condition": _LONE_EQ_RE.sub("==", e.regime_condition)})
        if e.regime_condition and _LONE_EQ_RE.search(e.regime_condition) else e
        for e in equations
    ]

    # The formal verifier refuses radicals of dimensional quantities (no symbolic unit-root normalization), so a boundary
    # question whose reported control is `p = sqrt(p_sq)` would end inconclusive after sealing. When the root feeds nothing but
    # the requested quantity, the radicand is reported instead: the root is a pure display step and the quote still binds the
    # request. Everything else (roots of dimensionless quantities, roots that other equations use) is left untouched.
    has_boundary_claim = any(i.role == "HYPOTHESIS_CLAIM" and i.quantifier == "boundary_threshold" for i in new_items)
    if has_boundary_claim:
        by_name = {s_.name: s_ for s_ in symbols}
        requested = {i.predicate_expr.strip() for i in new_items if i.role == "REQUESTED_QUANTITY"}
        for e in list(equations):
            m = _PLAIN_SQRT_RE.match(e.rhs or "")
            target = (e.lhs or "").strip()
            if not m or target not in requested or target not in by_name or by_name[target].role != "output_metric":
                continue
            radicand = m.group("y") or m.group("y2")
            ry = by_name.get(radicand)
            if ry is None or ry.unit.strip() in ("", "1", "dimensionless"):
                continue
            elsewhere = [o for o in equations if o is not e and re.search(rf"\b{re.escape(target)}\b", f"{o.lhs} {o.rhs} {o.solve_for} {o.regime_condition}")]
            used = [
                i for i in new_items
                if i.role != "REQUESTED_QUANTITY" and re.search(rf"\b{re.escape(target)}\b", i.predicate_expr)
            ] + [f for f in functionals if re.search(rf"\b{re.escape(target)}\b", f"{f.id} {f.target}")]
            if elsewhere or used:
                continue
            equations = [o for o in equations if o is not e]
            symbols = [
                s_.model_copy(update={"role": "output_metric"}) if s_.name == radicand else s_
                for s_ in symbols if s_.name != target
            ]
            new_items = [
                i.model_copy(update={"predicate_expr": radicand, "unit": ry.unit})
                if i.role == "REQUESTED_QUANTITY" and i.predicate_expr.strip() == target else i
                for i in new_items
            ]
            assumptions = [a for a in assumptions if a.symbol_or_eq_ref not in (target, e.id)]
            by_name = {s_.name: s_ for s_ in symbols}
            ledger_notes.append(f"root_reported_as_radicand:{target}->{radicand}")
            advisories.append(
                f"Reporting {radicand!r} ({ry.unit}) instead of {target!r} = sqrt({radicand}): the verifier does not take roots "
                f"of dimensional quantities; {target} is the square root of the reported value."
            )

    # A reporting symbol nobody defines, uses or asserts anything about (a derived "T_crit" declared next to a requested
    # quantity, with no equation) can never be computed. It is dropped with an advisory instead of failing the whole run
    # with E_UNDERDETERMINED_SYSTEM. A symbol that any equation, functional, pool, family or non-request claim touches is kept.
    touched: set[str] = set()
    for e in equations:
        touched.update(_IDENT_SCAN_RE.findall(f"{e.lhs} {e.rhs} {e.solve_for} {e.regime_condition}"))
    for fam in blueprint.families:
        touched.update(_IDENT_SCAN_RE.findall(f"{fam.state_name} {fam.rhs_expr}"))
    for fn in functionals:
        touched.update(_IDENT_SCAN_RE.findall(f"{fn.id} {fn.target}"))
    for pool in blueprint.conservation_pools:
        touched.update(pool.members)
        touched.update(_IDENT_SCAN_RE.findall(pool.total_expr))
    for an in blueprint.analyses:
        touched.update(_IDENT_SCAN_RE.findall(str(an.model_dump(mode="json"))))
    for item in new_items:
        if item.role != "REQUESTED_QUANTITY":
            touched.update(_IDENT_SCAN_RE.findall(item.predicate_expr))
    # Only when the question asks for a boundary (a boundary_threshold claim): the compiler's boundary certificate reports
    # where the claim stops holding, so a separate "boundary value" symbol is redundant. Any other requested quantity that
    # nothing defines must still fail as E_UNDERDETERMINED_SYSTEM instead of vanishing from the answer.
    orphans = {
        s_.name for s_ in symbols
        if has_boundary_claim and s_.role in ("auxiliary", "output_metric") and not s_.value_expr.strip()
        and s_.name not in touched
    } if has_boundary_claim else set()
    # Without a boundary claim only a symbol that NOTHING mentions (not even a requested quantity) is dropped: it cannot affect
    # any equation, claim or report, and keeping it only turns an unused declaration into E_UNDERDETERMINED_SYSTEM.
    requested_names = {n for i in new_items if i.role == "REQUESTED_QUANTITY" for n in _IDENT_SCAN_RE.findall(i.predicate_expr)}
    orphans |= {
        s_.name for s_ in symbols
        if s_.role in ("auxiliary", "output_metric") and not s_.value_expr.strip()
        and s_.name not in touched and s_.name not in requested_names
    }
    if orphans:
        symbols = [s_ for s_ in symbols if s_.name not in orphans]
        new_items = [i for i in new_items if not (i.role == "REQUESTED_QUANTITY"
                                                  and set(_IDENT_SCAN_RE.findall(i.predicate_expr)) & orphans)]
        assumptions = [a for a in assumptions if a.symbol_or_eq_ref not in orphans]
        for name in sorted(orphans):
            ledger_notes.append(f"dropped_undefined_reporting_symbol:{name}")
            advisories.append(f"Dropped {name!r}: it has no defining equation and no value, so it cannot be computed or reported.")

    updated = blueprint.model_copy(
        update={
            "independent_var": indep_var_out,
            "horizon_high": horizon_high_out,
            "symbols": symbols,
            "equations": equations,
            "functionals": functionals,
            "intent_items": new_items,
            "assumptions_ledger": assumptions,
        }
    )
    return NormalizationResult(
        blueprint=updated,
        advisories=tuple(advisories),
        temporal_functional_bindings=temporal_bindings,
        ledger_notes=tuple(ledger_notes),
    )


def pre_normalize_raw_blueprint(raw: dict[str, Any]) -> dict[str, Any]:
    """Deterministic lossless pre-validation cleanup on raw Stage 2 JSON before Pydantic validation.

    - Coerces numeric JSON scalars (`int`/`float`) to `str` on string-typed schema fields
      (e.g. `value_expr`, `domain_low`, `domain_high`, `horizon_low`, `horizon_high`, `total_expr`).
    - Drops redundant `role == "constant"` declarations of built-in math constants (`pi`, `e`)
      and any `assumptions_ledger` entries referencing them.
    - Disambiguates duplicate `id` values in `equations` and `assumptions_ledger` (`_2`, `_3`, ...).
    """
    if not isinstance(raw, dict):
        return raw
    out = dict(raw)

    def _to_str(v: Any) -> Any:
        if v is None:
            return ""
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return str(v)
        return v

    for rk in ("horizon_low", "horizon_high", "independent_var", "problem_summary"):
        if rk in out:
            out[rk] = _to_str(out[rk])

    # 1. Coerce numeric scalars on symbols + drop built-in constant re-declarations ("pi", "e")
    dropped_builtins: set[str] = set()
    syms = out.get("symbols")
    if isinstance(syms, list):
        kept_syms = []
        for s in syms:
            if not isinstance(s, dict):
                kept_syms.append(s)
                continue
            if _restates_builtin(s):
                dropped_builtins.add(str(s.get("name")))
                continue
            sc = dict(s)
            for sk in ("value_expr", "domain_low", "domain_high", "unit", "description"):
                if sk in sc:
                    sc[sk] = _to_str(sc[sk])
            if isinstance(sc.get("discrete_values"), list):
                sc["discrete_values"] = [_to_str(x) for x in sc["discrete_values"]]
            kept_syms.append(sc)
        out["symbols"] = kept_syms

    # 1b. If a functional id collides with a declared symbol that has no defining equation,
    # drop the redundant symbol declaration (IntentFunctional already defines that output symbol).
    funcs_raw = out.get("functionals")
    eqs_raw = out.get("equations")
    if isinstance(funcs_raw, list) and isinstance(out.get("symbols"), list):
        func_ids_raw = {str(f.get("id", "")) for f in funcs_raw if isinstance(f, dict) and f.get("id")}
        if func_ids_raw:
            eq_lhs_raw = {
                str(e.get("lhs", "")).strip()
                for e in (eqs_raw if isinstance(eqs_raw, list) else [])
                if isinstance(e, dict)
            }
            out["symbols"] = [
                s for s in out["symbols"]
                if not (
                    isinstance(s, dict)
                    and str(s.get("name", "")) in func_ids_raw
                    and str(s.get("name", "")) not in eq_lhs_raw
                )
            ]

    # 2. Coerce numeric scalars on pools/functionals/intent_items
    for col, fields in (
        ("conservation_pools", ("total_expr",)),
        ("functionals", ("window_low", "window_high")),
        ("intent_items", ("predicate_expr", "unit", "source_quote")),
    ):
        items = out.get(col)
        if isinstance(items, list):
            fixed = []
            for item in items:
                if isinstance(item, dict):
                    ic = dict(item)
                    for fk in fields:
                        if fk in ic:
                            ic[fk] = _to_str(ic[fk])
                    if col == "conservation_pools" and isinstance(ic.get("coefficients"), list):
                        ic["coefficients"] = [_to_str(c) for c in ic["coefficients"]]
                    fixed.append(ic)
                else:
                    fixed.append(item)
            out[col] = fixed

    # 3. Disambiguate duplicate ids in equations and assumptions_ledger + coerce str fields
    for col in ("equations", "assumptions_ledger"):
        items = out.get(col)
        if not isinstance(items, list):
            continue
        seen: set[str] = set()
        new_items = []
        for item in items:
            if not isinstance(item, dict):
                new_items.append(item)
                continue
            if col == "assumptions_ledger" and dropped_builtins and item.get("symbol_or_eq_ref") in dropped_builtins:
                continue
            ic = dict(item)
            for fk in ("lhs", "rhs", "solve_for", "regime_condition", "assumption_text", "justification", "symbol_or_eq_ref"):
                if fk in ic:
                    ic[fk] = _to_str(ic[fk])
            iid = str(ic.get("id", ""))
            if iid and iid in seen:
                suffix = 2
                cand = f"{iid}_{suffix}"
                while cand in seen:
                    suffix += 1
                    cand = f"{iid}_{suffix}"
                ic["id"] = cand
                iid = cand
            if iid:
                seen.add(iid)
            new_items.append(ic)
        out[col] = new_items

    return out
