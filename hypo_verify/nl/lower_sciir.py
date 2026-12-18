"""Pass 6–7 (Research): Lower `IntentBlueprint` to `FrozenSymbolTable` + `ModelBodyDraft` and seal via Rust."""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
import json
import math
import re
from typing import Any

from hypo_verify.ir.expr_ast import BoolN, Cmp, Cond, Expr, expr_free_symbols
from hypo_verify.ir.ihcg_bridge import (
    SealedSciIR,
    domain_commit_raw,
    jcs_canonicalize,
    seal_sciir_ihcg,
)
from hypo_verify.ir.provenance import _NUMBER
from hypo_verify.ir.schema import (
    trajectory_reduction_diagnostics,
    AlgebraicClosureConfig,
    Archetype,
    AssumptionEntry,
    ConservationPoolSpec,
    FixedPointConfig,
    FrozenSymbolTable,
    IntervalBound,
    ModelBodyDraft,
    MonteCarloConfig,
    OdePdeConfig,
    ParamSweepConfig,
    RawEquationDraft,
    RawLetDraft,
    RawObligationDraft,
    ScientificDomain,
    SiDimension,
    SlotRole,
    SymbolDecl,
    derive_archetype,
)
from hypo_verify.ir.state_family import BoundarySpec, StateFamily, expand_state_family
from hypo_verify.ir.typechecker import scope_check_and_lower
from hypo_verify.ir.unit_algebra import (
    NodeUnit,
    UnitAlgebraError,
    parse_unit_checked,
    rewrite_expression_units,
)
from hypo_verify.ir.units import _dim_sub
from hypo_verify.nl.contracts import DiagnosticItem, IntentBlueprint
from hypo_verify.nl.expressions import (
    eval_constant_expr,
    parse_and_validate_expr,
    parse_predicate,
    render_for_sciir,
)
from hypo_verify.nl.functional_spec import POINT_OPS, check_functional
from hypo_verify.nl.structure import EquationGroup, StructuralAnalysis

DOMAIN_BLUEPRINT = 0x06

_QUANT_MAP = {
    "forall_domain": "FORALL",
    "point_eval": "FORALL",
    "at_final_time": "FORALL",
    "at_steady_state": "FORALL",
    "exists_domain": "EXISTS",
    "boundary_threshold": "BOUNDARY",
    "none": "FORALL",
}
_CMP_OP_STR = {"lt": "<", "le": "<=", "gt": ">", "ge": ">=", "eq": "==", "ne": "!="}
_REDUCTION_MAP = {
    "max": "TRAJECTORY_MAX",
    "min": "TRAJECTORY_MIN",
    "final": "TRAJECTORY_FINAL",
    "peak_abs": "TRAJECTORY_MAX",  # max of |x| (the `abs` fold below)
}


def _lowered_window(fn: Any) -> tuple[float, float] | None:
    """The interval a *validated* functional reduces over (``None``: the whole horizon).

    A point reduction (``final``) has no interval: a redundant window it carries (validated to end at the horizon end) is ignored.
    """
    if fn.op in POINT_OPS or not (fn.window_low.strip() and fn.window_high.strip()):
        return None
    return float(Fraction(fn.window_low.strip())), float(Fraction(fn.window_high.strip()))


@dataclass(frozen=True)
class ResearchLoweringResult:
    ok: bool
    diagnostics: tuple[DiagnosticItem, ...]
    sealed: SealedSciIR | None = None
    blueprint_jcs: str = ""
    blueprint_digest: str = ""
    horizon_override: tuple[float, float] | None = None
    min_steps: int | None = None
    analyses: tuple[dict[str, Any], ...] = ()
    unit_conversions: tuple[dict[str, str], ...] = ()


def _sanitize_for_jcs(obj: Any) -> Any:
    """Normalize `-0.0` to `0.0` and reject non-finite numbers or unsafe integers."""
    if isinstance(obj, bool) or obj is None or isinstance(obj, str):
        return obj
    if isinstance(obj, int):
        if abs(obj) > 9_007_199_254_740_991:
            raise ValueError(f"Integer {obj} outside exact IEEE-754 safe range")
        return obj
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float {obj!r} forbidden in canonical blueprint")
        return 0.0 if obj == 0.0 else obj
    if isinstance(obj, list):
        return [_sanitize_for_jcs(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _sanitize_for_jcs(v) for k, v in obj.items()}
    return obj


def canonicalize_blueprint(blueprint: IntentBlueprint) -> tuple[str, str]:
    """Return `(jcs_text, domain_0x06_blake3_hex)`."""
    clean = _sanitize_for_jcs(blueprint.model_dump(mode="json"))
    jcs_text = jcs_canonicalize(json.dumps(clean, ensure_ascii=False))
    digest = domain_commit_raw(DOMAIN_BLUEPRINT, jcs_text.encode("utf-8"))
    return jcs_text, digest


def _eval_numeric_field(text: str, declared: frozenset[str], sym_id: str) -> tuple[float | None, DiagnosticItem | None]:
    s = text.strip()
    if not s:
        return None, None
    val, diags = parse_and_validate_expr(s, declared_symbols=declared, collection="symbols", item_id=sym_id)
    if diags or val is None:
        return None, diags[0] if diags else DiagnosticItem(
            error_code="E_PARSE_SYNTAX",
            offending_collection="symbols",
            offending_id=sym_id,
            math_explanation=f"Invalid numeric expression {text!r}.",
            valid_options=[],
        )
    frac = eval_constant_expr(val.ast)
    if frac is None:
        return None, DiagnosticItem(
            error_code="E_PARSE_SYNTAX",
            offending_collection="symbols",
            offending_id=sym_id,
            math_explanation=f"Expected a numeric constant expression for {sym_id!r}, got {text!r}.",
            valid_options=[],
        )
    fval = float(frac)
    if not math.isfinite(fval):
        return None, DiagnosticItem(
            error_code="E_PARSE_SYNTAX",
            offending_collection="symbols",
            offending_id=sym_id,
            math_explanation=f"Non-finite constant value for {sym_id!r}.",
            valid_options=[],
        )
    return (0.0 if fval == 0.0 else fval), None


_IDENTIFIER = re.compile(r"[A-Za-z_]\w*")


def _initial_source(state: Any, symbols: dict[str, Any]) -> Any | None:
    """The declared parameter or constant a STATE starts at (`v1(0) = v0`), or None when its value is not written that way.

    Only a single declared `parameter` or `constant` qualifies. A name that is undeclared, is another state, an
    auxiliary or the state itself is not a source, so it keeps failing as an undefined symbol."""
    text = state.value_expr.strip()
    if state.role != "state" or not _IDENTIFIER.fullmatch(text):
        return None
    source = symbols.get(text)
    return source if source is not None and source.role in ("parameter", "constant") else None


def _nominal_value(symbol: Any) -> tuple[float | None, DiagnosticItem | None]:
    """The value a parameter or constant has at the nominal point: its own value, else the midpoint of its range."""
    value, diag = _eval_numeric_field(symbol.value_expr, frozenset(), symbol.name)
    if diag is not None or value is not None:
        return value, diag
    low, ldiag = _eval_numeric_field(symbol.domain_low, frozenset(), symbol.name)
    high, hdiag = _eval_numeric_field(symbol.domain_high, frozenset(), symbol.name)
    if ldiag or hdiag:
        return None, ldiag or hdiag
    if low is None or high is None:
        return None, None
    return low / 2 + high / 2, None


def _combine_regime_group(group: EquationGroup) -> Expr:
    """Fold a piecewise regime group into nested `Cond(guard, rhs, ...)`."""
    if len(group.parsed_rhs) == 1 and group.parsed_guards[0] is None:
        return group.parsed_rhs[0].ast
    acc: Expr = group.parsed_rhs[-1].ast
    for rhs_v, guard in reversed(list(zip(group.parsed_rhs[:-1], group.parsed_guards[:-1]))):
        if guard is None:
            acc = rhs_v.ast
        else:
            acc = Cond(pred=guard, then_expr=rhs_v.ast, else_expr=acc)
    return acc


def _extract_config_settings(blueprint: IntentBlueprint) -> tuple[dict[str, float], list[DiagnosticItem]]:
    cfg: dict[str, float] = {}
    diags: list[DiagnosticItem] = []
    for item in blueprint.intent_items:
        if item.role != "SIMULATION_CONFIG" or item.config_key == "none":
            continue
        nums = _NUMBER.findall(item.predicate_expr)
        if not nums:
            continue
        try:
            cfg[item.config_key] = float(nums[-1].replace("−", "-"))
        except ValueError:
            pass
    return cfg, diags


def lower_to_sciir(
    blueprint: IntentBlueprint,
    analysis: StructuralAnalysis,
    *,
    user_prompt: str,
    temporal_bindings: dict[str, tuple[str, str]] | None = None,
    ledger_notes: tuple[str, ...] = (),
) -> ResearchLoweringResult:
    """Lower a validated Research `IntentBlueprint` through Pass 2 + Rust `scope_check_and_lower` + `seal_sciir_ihcg`."""
    diags: list[DiagnosticItem] = []
    t_bindings = temporal_bindings or {}

    try:
        bp_jcs, bp_digest = canonicalize_blueprint(blueprint)
    except ValueError as exc:
        return ResearchLoweringResult(
            ok=False,
            diagnostics=(
                DiagnosticItem(
                    error_code="E_SCHEMA",
                    offending_collection="root",
                    offending_id="root",
                    math_explanation=str(exc),
                    valid_options=[],
                ),
            ),
        )

    ir_id = f"nl_{bp_digest[:16]}"
    declared_names = frozenset(s.name for s in blueprint.symbols)

    # 1. Parse symbol units (Pass 2)
    sym_units: dict[str, NodeUnit] = {}
    parsed_unit_objs: dict[str, Any] = {}
    for s in blueprint.symbols:
        try:
            up = parse_unit_checked(s.unit or "1")
            parsed_unit_objs[s.name] = up
            sym_units[s.name] = NodeUnit(dim=up.dim, scale=up.scale, offset=up.offset, kind=up.kind)
        except UnitAlgebraError as exc:
            diags.append(
                DiagnosticItem(
                    error_code=exc.code,  # type: ignore[arg-type]
                    offending_collection="symbols",
                    offending_id=s.name,
                    math_explanation=exc.message,
                    valid_options=[],
                )
            )
    if diags:
        return ResearchLoweringResult(ok=False, diagnostics=tuple(diags), blueprint_jcs=bp_jcs, blueprint_digest=bp_digest)

    # 2. Extract config settings and check forcing step cap (<= 4096)
    cfg_vals, cfg_diags = _extract_config_settings(blueprint)
    diags.extend(cfg_diags)
    has_piecewise = any(len(g.equations) > 1 for g in analysis.groups.values())
    min_steps = int(cfg_vals["min_steps"]) if "min_steps" in cfg_vals else None
    if min_steps is not None and has_piecewise and min_steps > 4096:
        diags.append(
            DiagnosticItem(
                error_code="E_CONTRACT_VIOLATION",
                offending_collection="intent_items",
                offending_id="min_steps",
                math_explanation=f"Requested min_steps={min_steps} exceeds piecewise forcing alignment cap of 4096.",
                valid_options=["4096"],
            )
        )

    # 3. Validate functionals: min/max/peak_abs over the horizon or a closed in-horizon window, and final.
    #    `period`, a windowed `final` and any window outside the integrated horizon fail closed.
    try:
        _hlo = float(Fraction(blueprint.horizon_low.strip())) if blueprint.horizon_low.strip() else 0.0
        _hhi = float(Fraction(blueprint.horizon_high.strip())) if blueprint.horizon_high.strip() else 10.0
    except (ValueError, ZeroDivisionError):
        _hlo, _hhi = 0.0, 10.0
    for fn in blueprint.functionals:
        _problem = check_functional(fn, (_hlo, _hhi), str(getattr(blueprint, "independent_var", "") or ""))
        if _problem is not None:
            diags.append(
                DiagnosticItem(
                    error_code=_problem.code,  # type: ignore[arg-type]
                    offending_collection="functionals",
                    offending_id=fn.id,
                    math_explanation=_problem.message,
                    valid_options=list(_problem.options),
                )
            )

    if diags:
        return ResearchLoweringResult(ok=False, diagnostics=tuple(diags), blueprint_jcs=bp_jcs, blueprint_digest=bp_digest)

    # 4. Build FrozenSymbolTable (symbols, roles, bounds, initial values)
    # Determine which auxiliary / input_signal symbols become LetBindings vs DERIVED_OBSERVABLE
    # Rule (Section 4.4): auxiliary / input_signal -> LetBinding if any dynamics depends on it, else DERIVED_OBSERVABLE
    let_targets: list[str] = []
    obs_targets: list[str] = []
    for t in analysis.let_order:
        s = next((x for x in blueprint.symbols if x.name == t), None)
        if s is None:
            continue
        if s.role in ("auxiliary", "input_signal", "output_metric") and t in analysis.dynamic_deps:
            let_targets.append(t)
        elif s.role in ("auxiliary", "input_signal", "output_metric"):
            obs_targets.append(t)

    # Also ensure any let dependency of a let is a let (Chk-ODE-RHS: observables never feed lets/dynamics)
    let_set = set(let_targets)
    changed = True
    while changed:
        changed = False
        for t in list(let_set):
            for dep in analysis.groups[t].free_symbols:
                if dep in obs_targets and dep not in let_set:
                    obs_targets.remove(dep)
                    let_set.add(dep)
                    changed = True
    let_targets = [t for t in analysis.let_order if t in let_set]

    # A formula that a balance or rate reads and the claim names stays a quantity, and the dynamics read a let copy of it.
    # Inlining it into the claim would put the formula's constants there, and the claim would no longer match the user's quote.
    let_alias: dict[str, str] = {}
    if analysis.research_archetype in ("FIXED_POINT", "ODE_PDE"):
        claimed = {name for item in blueprint.intent_items if item.role == "HYPOTHESIS_CLAIM"
                   for name in re.findall(r"[^\W\d]\w*", item.predicate_expr)}
        for t in let_targets:
            if t in claimed:
                alias = f"{t}_in_dynamics"
                while alias in declared_names:
                    alias += "_"
                let_alias[t] = alias
    obs_targets = [t for t in analysis.let_order if t in obs_targets or t in let_alias]

    def _read_alias(expr_text: str) -> str:
        for name, alias in let_alias.items():
            expr_text = re.sub(rf"\b{re.escape(name)}\b", alias, expr_text)
        return expr_text

    symbol_decls: list[SymbolDecl] = []
    symbols_by_name = {s.name: s for s in blueprint.symbols}
    family_state_names = {f.state_name for f in blueprint.families}
    sym_numeric_values: dict[str, float] = {}

    for s in blueprint.symbols:
        if (s.name in let_set and s.name not in let_alias) or s.name in family_state_names:
            # Let bindings are declared in ModelBodyDraft.let_bindings, not FrozenSymbolTable
            if s.value_expr.strip():
                v, _ = _eval_numeric_field(s.value_expr, frozenset(), s.name)
                if v is not None:
                    sym_numeric_values[s.name] = v
            continue
        source = _initial_source(s, symbols_by_name)
        if source is None:
            val, vdiag = _eval_numeric_field(s.value_expr, frozenset(), s.name)
        else:
            # `state(0) = parameter`: the state starts at the parameter's value, whatever value a sweep gives it.
            up_s, up_p = parsed_unit_objs[s.name], parsed_unit_objs[source.name]
            if (up_s.dim, up_s.scale, up_s.offset) != (up_p.dim, up_p.scale, up_p.offset):
                diags.append(DiagnosticItem(
                    error_code="E_DIMENSIONAL_MISMATCH", offending_collection="symbols", offending_id=s.name,
                    math_explanation=(f"state {s.name!r} [{s.unit or '1'}] starts at parameter {source.name!r} "
                                      f"[{source.unit or '1'}]: the two must be in the same unit."),
                    valid_options=[]))
                continue
            val, vdiag = _nominal_value(source)
            if val is None and vdiag is None:
                vdiag = DiagnosticItem(
                    error_code="E_UNDERDETERMINED_SYSTEM", offending_collection="symbols", offending_id=s.name,
                    math_explanation=(f"state {s.name!r} starts at parameter {source.name!r}, which has neither a value "
                                      "nor a finite range."),
                    valid_options=[])
        if vdiag:
            diags.append(vdiag)
            continue
        lo, ldiag = _eval_numeric_field(s.domain_low, frozenset(), s.name)
        hi, hdiag = _eval_numeric_field(s.domain_high, frozenset(), s.name)
        if ldiag:
            diags.append(ldiag)
        if hdiag:
            diags.append(hdiag)
        if val is not None:
            sym_numeric_values[s.name] = val

        # An equilibrium unknown has no initial condition: its stated search range is what defines it, and the range's
        # midpoint (the default below) only starts the solver. A state that is integrated in time still needs its value.
        if s.role == "state" and val is None and analysis.research_archetype == "FIXED_POINT":
            if lo is None or hi is None or not lo < hi:
                diags.append(
                    DiagnosticItem(
                        error_code="E_DOMAIN_UNBOUND",
                        offending_collection="symbols",
                        offending_id=s.name,
                        math_explanation=(f"equilibrium unknown {s.name!r} needs the finite range the prompt states "
                                          "(domain_low < domain_high) or a numeric value_expr."),
                        valid_options=[],
                    )
                )
                continue
        elif s.role in ("state", "constant") and val is None:
            diags.append(
                DiagnosticItem(
                    error_code="E_UNDERDETERMINED_SYSTEM",
                    offending_collection="symbols",
                    offending_id=s.name,
                    math_explanation=f"{s.role} symbol {s.name!r} requires a numeric value_expr.",
                    valid_options=[],
                )
            )
            continue

        if s.role == "state":
            slot_role = SlotRole.STATE
        elif s.role == "parameter" or (s.role == "input_signal" and s.name not in analysis.groups):
            slot_role = SlotRole.CONTROL_PARAM
        elif s.role == "constant":
            slot_role = SlotRole.CONSTANT
        elif s.role == "independent":
            slot_role = SlotRole.INDEPENDENT_VAR
        else:
            slot_role = SlotRole.DERIVED_OBSERVABLE

        bounds = IntervalBound(lo=lo, hi=hi) if (lo is not None and hi is not None) else None
        if slot_role in (SlotRole.CONTROL_PARAM, SlotRole.CONSTANT) and bounds is None and val is not None:
            bounds = IntervalBound(lo=val, hi=val)

        dvals: list[float] | None = None
        if s.discrete_values:
            dvals = []
            for dv in s.discrete_values:
                fv, fdiag = _eval_numeric_field(dv, frozenset(), s.name)
                if fdiag:
                    diags.append(fdiag)
                elif fv is not None:
                    dvals.append(fv)

        up = parsed_unit_objs[s.name]
        dim_obj = SiDimension(
            exponents=[(f.numerator, f.denominator) for f in up.dim],
            unit_label=s.unit or "1",
        )
        if slot_role == SlotRole.INDEPENDENT_VAR:
            default_val = val if val is not None else (lo if lo is not None else _hlo)
        else:
            default_val = (
                val
                if val is not None
                else (lo / 2 + hi / 2 if (lo is not None and hi is not None) else 0.0)
            )
        symbol_decls.append(
            SymbolDecl(
                name=s.name,
                display_symbol=blueprint.quantity_aliases.get(s.name, ""),
                role=slot_role,
                dimension=dim_obj,
                initial_or_default=default_val,
                domain=bounds,
                strictly_positive=(s.positivity == "positive"),
                discrete_values=dvals,
                description=s.description,
                initial_from=source.name if source is not None else None,
            )
        )

    # Add functional symbols as DERIVED_OBSERVABLE
    for fn in blueprint.functionals:
        target_up = parsed_unit_objs[fn.target]
        target_unit_lbl = next(s.unit for s in blueprint.symbols if s.name == fn.target)
        symbol_decls.append(
            SymbolDecl(
                name=fn.id,
                role=SlotRole.DERIVED_OBSERVABLE,
                dimension=SiDimension(
                    exponents=[(f.numerator, f.denominator) for f in target_up.dim],
                    unit_label=target_unit_lbl or "1",
                ),
                description=f"Trajectory {fn.op} of {fn.target}",
            )
        )
        sym_units[fn.id] = sym_units[fn.target]

    # Expand PDE families via hardened `expand_state_family`
    family_dynamics: list[RawEquationDraft] = []
    for fam in blueprint.families:
        base_sym = next(s for s in blueprint.symbols if s.name == fam.state_name)
        base_up = parsed_unit_objs[fam.state_name]
        bcs: list[BoundarySpec] = []
        for ax_idx, ax in enumerate(fam.axes):
            bcs.append(
                BoundarySpec(
                    axis=ax_idx,
                    side="LOW",
                    kind=ax.bc_low_kind.upper(),  # type: ignore[arg-type]
                    value_text=ax.bc_low_value or "0.0",
                )
            )
            bcs.append(
                BoundarySpec(
                    axis=ax_idx,
                    side="HIGH",
                    kind=ax.bc_high_kind.upper(),  # type: ignore[arg-type]
                    value_text=ax.bc_high_value or "0.0",
                )
            )
        sf = StateFamily(
            name=fam.state_name,
            shape=[ax.grid_points for ax in fam.axes],
            length_symbols=[ax.length_symbol for ax in fam.axes],
            coordinate_symbols=[ax.coordinate_symbol for ax in fam.axes],
            initial_text=base_sym.value_expr or "0.0",
            rhs_text=fam.rhs_expr,
            boundaries=bcs,
        )
        length_vals = {ax.length_symbol: sym_numeric_values.get(ax.length_symbol, 1.0) for ax in fam.axes}
        try:
            exp_res = expand_state_family(
                sf,
                length_values=length_vals,
                existing_symbol_count=len(symbol_decls),
                initial_env=sym_numeric_values,
            )
        except ValueError as exc:
            code = "E_STATE_FAMILY_BUDGET" if "BUDGET" in str(exc) else "E_CONTRACT_VIOLATION"
            diags.append(
                DiagnosticItem(
                    error_code=code,  # type: ignore[arg-type]
                    offending_collection="families",
                    offending_id=fam.id,
                    math_explanation=str(exc),
                    valid_options=[],
                )
            )
            continue
        for sl in exp_res["slots"]:
            symbol_decls.append(
                SymbolDecl(
                    name=sl["name"],
                    role=SlotRole.STATE if sl["role"] == "STATE" else SlotRole.CONSTANT,
                    dimension=SiDimension(
                        exponents=[(f.numerator, f.denominator) for f in base_up.dim],
                        unit_label=base_sym.unit or "1",
                    ),
                    initial_or_default=sl["initial_or_default"],
                )
            )
        for eq_d in exp_res["equations"]:
            family_dynamics.append(
                RawEquationDraft(target=eq_d["target"], semantics="DERIVATIVE", expr_text=eq_d["expr_text"])
            )

    if diags:
        return ResearchLoweringResult(ok=False, diagnostics=tuple(diags), blueprint_jcs=bp_jcs, blueprint_digest=bp_digest)

    # 5. Pass 2 unit-scale rewriting for lets, dynamics, and observables
    indep_unit = sym_units.get(blueprint.independent_var) if blueprint.independent_var else None
    unit_conversions: list[dict[str, str]] = []
    let_drafts: list[RawLetDraft] = []
    dyn_drafts: list[RawEquationDraft] = list(family_dynamics)
    obs_drafts: list[RawEquationDraft] = []

    for t in let_targets:
        grp = analysis.groups[t]
        combined = _combine_regime_group(grp)
        try:
            rew = rewrite_expression_units(combined, sym_units.get(t), sym_units, render_dialect="sci_text")
        except UnitAlgebraError as exc:
            diags.append(
                DiagnosticItem(
                    error_code=exc.code,  # type: ignore[arg-type]
                    offending_collection="equations",
                    offending_id=grp.equations[0].id,
                    math_explanation=exc.message,
                    valid_options=[],
                )
            )
            continue
        up_t = parsed_unit_objs.get(t)
        let_dim = (
            SiDimension(
                exponents=[(f.numerator, f.denominator) for f in up_t.dim],
                unit_label=next((s.unit for s in blueprint.symbols if s.name == t), "1") or "1",
            )
            if up_t is not None
            else None
        )
        let_drafts.append(RawLetDraft(name=let_alias.get(t, t), expr_text=_read_alias(render_for_sciir(rew.expr)),
                                      dimension=let_dim))
        if rew.changed and t not in let_alias:  # an aliased formula is recorded once, as the observable
            unit_conversions.append({"target": t, "factors": ", ".join(c.factor for c in rew.conversions)})

    for tgt, grp in analysis.groups.items():
        if grp.form not in ("ode", "implicit_residual", "fixed_point_map"):
            continue
        combined = _combine_regime_group(grp)
        if grp.form == "ode":
            sem = "DERIVATIVE"
            tu = sym_units.get(tgt)
            if tu is not None and indep_unit is not None:
                sc = tu.scale / indep_unit.scale
                eff_target: NodeUnit | None = NodeUnit(dim=_dim_sub(tu.dim, indep_unit.dim), scale=sc)
            else:
                eff_target = tu
        elif grp.form == "implicit_residual":
            sem = "RESIDUAL"
            eff_target = None
        else:
            sem = "MAP"
            eff_target = sym_units.get(tgt)
        try:
            rew = rewrite_expression_units(combined, eff_target, sym_units, render_dialect="sci_text")
        except UnitAlgebraError as exc:
            diags.append(
                DiagnosticItem(
                    error_code=exc.code,  # type: ignore[arg-type]
                    offending_collection="equations",
                    offending_id=grp.equations[0].id,
                    math_explanation=exc.message,
                    valid_options=[],
                )
            )
            continue
        dyn_drafts.append(RawEquationDraft(target=tgt, semantics=sem, expr_text=_read_alias(render_for_sciir(rew.expr))))
        if rew.changed:
            unit_conversions.append({"target": tgt, "factors": ", ".join(c.factor for c in rew.conversions)})

    # Helper: lift bare numeric literals added/subtracted to a dimensioned target
    # (e.g. T_K = T_C + 273.15) into explicit dimensioned CONSTANT symbols so
    # downstream Buckingham-Pi dimensional homogeneity checks stay strictly exact.
    _offset_idx = 0

    def _lift_dim_offset(expr_node: Expr, target_unit: NodeUnit | None, target_label: str) -> Expr:
        nonlocal _offset_idx
        if target_unit is None or all(e == 0 for e in target_unit.dim):
            return expr_node
        from hypo_verify.ir.expr_ast import Binary as _Binary, Const as _Const, Sym as _Sym, Unary as _Unary

        if not isinstance(expr_node, _Binary) or expr_node.op not in ("add", "sub"):
            return expr_node

        def _const_val(n: Expr) -> float | None:
            if isinstance(n, _Const):
                return n.as_float()
            if isinstance(n, _Unary) and n.op == "neg" and isinstance(n.arg, _Const):
                return -n.arg.as_float()
            return None

        lv = _const_val(expr_node.lhs)
        rv = _const_val(expr_node.rhs)
        if (lv is None) == (rv is None):
            return expr_node
        val = rv if rv is not None else lv
        assert val is not None
        cname = f"_dim_offset_{_offset_idx}"
        while cname in declared_names or any(sd.name == cname for sd in symbol_decls):
            _offset_idx += 1
            cname = f"_dim_offset_{_offset_idx}"
        _offset_idx += 1
        symbol_decls.append(
            SymbolDecl(
                name=cname,
                role=SlotRole.CONSTANT,
                dimension=SiDimension(
                    exponents=[(f.numerator, f.denominator) for f in target_unit.dim],
                    unit_label=target_label or "1",
                ),
                initial_or_default=val,
                domain=IntervalBound(lo=val, hi=val),
            )
        )
        if rv is not None:
            return _Binary(op=expr_node.op, lhs=expr_node.lhs, rhs=_Sym(name=cname))
        return _Binary(op=expr_node.op, lhs=_Sym(name=cname), rhs=expr_node.rhs)

    for t in obs_targets:
        grp = analysis.groups[t]
        combined = _combine_regime_group(grp)
        try:
            rew = rewrite_expression_units(combined, sym_units.get(t), sym_units, render_dialect="sci_text")
        except UnitAlgebraError as exc:
            diags.append(
                DiagnosticItem(
                    error_code=exc.code,  # type: ignore[arg-type]
                    offending_collection="equations",
                    offending_id=grp.equations[0].id,
                    math_explanation=exc.message,
                    valid_options=[],
                )
            )
            continue
        lifted_expr = _lift_dim_offset(rew.expr, sym_units.get(t), next((s.unit for s in blueprint.symbols if s.name == t), "1"))
        obs_drafts.append(RawEquationDraft(target=t, semantics="ASSIGN", expr_text=render_for_sciir(lifted_expr)))
        if rew.changed:
            unit_conversions.append({"target": t, "factors": ", ".join(c.factor for c in rew.conversions)})

    # Add functional observables
    for fn in blueprint.functionals:
        _window = _lowered_window(fn)
        obs_drafts.append(
            RawEquationDraft(
                target=fn.id,
                semantics="ASSIGN",
                expr_text=fn.target,
                reduction=_REDUCTION_MAP[fn.op],
                window=_window,
                fold="abs" if fn.op == "peak_abs" else None,
            )
        )

    # 6. Lower HYPOTHESIS_CLAIM items to RawObligationDraft (never mutating claim numbers!)
    obligations: list[RawObligationDraft] = []
    all_decl_and_func = declared_names | frozenset(f.id for f in blueprint.functionals)
    for item in blueprint.intent_items:
        if item.role != "HYPOTHESIS_CLAIM":
            continue
        pred_text = item.predicate_expr
        if item.id in t_bindings:
            orig_state, fn_id = t_bindings[item.id]
            pred_text = re.sub(rf"\b{re.escape(orig_state)}\b", fn_id, pred_text)
        pred_ast, pred_syms, pdiags = parse_predicate(
            pred_text,
            declared_symbols=all_decl_and_func,
            collection="intent_items",
            item_id=item.id,
        )
        if pdiags or pred_ast is None:
            diags.extend(pdiags)
            continue

        # Flatten conjunctions; reject `!=`
        cmps: list[Cmp] = []

        def _collect_cmps(p: Any) -> bool:
            if isinstance(p, Cmp):
                cmps.append(p)
                return True
            if isinstance(p, BoolN) and p.op == "and":
                return all(_collect_cmps(a) for a in p.args)
            return False

        if not _collect_cmps(pred_ast):
            diags.append(
                DiagnosticItem(
                    error_code="E_UNSUPPORTED_SYNTAX",
                    offending_collection="intent_items",
                    offending_id=item.id,
                    math_explanation=f"Hypothesis claim {item.id!r} must be a comparison or conjunction of comparisons.",
                    valid_options=[],
                )
            )
            continue

        # Claim unit check (Section 5.2 rule 7): never rewrite claim numbers; synthesize `<sym>_claim_unit` if needed
        claim_unit_parse = None
        if item.unit.strip():
            try:
                claim_unit_parse = parse_unit_checked(item.unit.strip())
            except UnitAlgebraError as exc:
                diags.append(
                    DiagnosticItem(
                        error_code="E_CLAIM_UNIT_MISMATCH",
                        offending_collection="intent_items",
                        offending_id=item.id,
                        math_explanation=exc.message,
                        valid_options=[],
                    )
                )
                continue

        from hypo_verify.nl.contrast import is_statistical_claim

        if is_statistical_claim(item.predicate_expr):
            continue  # a probability statement is certified statistically (research/mc_replicates.py), never as a per-draw obligation

        thresholds = _NUMBER.findall(item.predicate_expr)
        for idx_c, cmp_node in enumerate(cmps):
            if cmp_node.op == "ne":
                diags.append(
                    DiagnosticItem(
                        error_code="E_UNSUPPORTED_SYNTAX",
                        offending_collection="intent_items",
                        offending_id=item.id,
                        math_explanation=f"Inequality '!=' is not supported in obligation {item.id!r}.",
                        valid_options=["<", "<=", ">", ">=", "=="],
                    )
                )
                continue

            def _render_obligation_side(node: Any) -> str:
                from hypo_verify.ir.expr_ast import Const as _Const
                if isinstance(node, _Const):
                    fr = node.as_fraction()
                    n, d = fr.numerator, fr.denominator
                    if d == 1:
                        return str(n)
                    # Exact terminating decimal iff denominator has only factors 2 and 5
                    rem = d
                    p2 = p5 = 0
                    while rem % 2 == 0:
                        rem //= 2
                        p2 += 1
                    while rem % 5 == 0:
                        rem //= 5
                        p5 += 1
                    if rem == 1:
                        k = max(p2, p5)
                        scaled = abs(n) * (10**k // d)
                        sign = "-" if n < 0 else ""
                        s_val = str(scaled).rjust(k + 1, "0")
                        dec = f"{s_val[:-k]}.{s_val[-k:]}".rstrip("0").rstrip(".")
                        return f"{sign}{dec}"
                return render_for_sciir(node)

            lhs_text = _render_obligation_side(cmp_node.lhs)
            rhs_text = _render_obligation_side(cmp_node.rhs)

            # The claim unit is the unit of a threshold literal (`T >= 350` in K). A comparison whose right side is itself
            # built from symbols (`P_L >= 0.8 * P_Lmax`) carries its own dimension; the typechecker verifies both sides agree.
            if claim_unit_parse is not None and not expr_free_symbols(cmp_node.rhs):
                from hypo_verify.ir.expr_ast import Sym as _Sym

                from hypo_verify.ir.expr_ast import Const as _Const

                # A literal zero threshold (`S > 0`, a stability margin or sign test) has no unit of its own:
                # the claim unit cannot contradict the symbol's dimension there.
                _zero_threshold = isinstance(cmp_node.rhs, _Const) and cmp_node.rhs.as_fraction() == 0
                if isinstance(cmp_node.lhs, _Sym) and cmp_node.lhs.name in sym_units:
                    su = sym_units[cmp_node.lhs.name]
                    if su.dim != claim_unit_parse.dim and not _zero_threshold:
                        diags.append(
                            DiagnosticItem(
                                error_code="E_CLAIM_UNIT_MISMATCH",
                                offending_collection="intent_items",
                                offending_id=item.id,
                                math_explanation=f"Claim {item.id!r} unit {item.unit!r} has incompatible dimension with {cmp_node.lhs.name!r}.",
                                valid_options=[],
                            )
                        )
                        continue
                    if su.scale != claim_unit_parse.scale and su.dim == claim_unit_parse.dim:
                        # Add derived observable `<name>_claim_unit = factor * <name>`
                        from hypo_verify.ir.unit_algebra import _mul_factor, _scale_ratio

                        fac = _scale_ratio(su.scale, claim_unit_parse.scale)
                        cu_name = f"{cmp_node.lhs.name}_claim_unit"
                        if not any(sd.name == cu_name for sd in symbol_decls):
                            symbol_decls.append(
                                SymbolDecl(
                                    name=cu_name,
                                    role=SlotRole.DERIVED_OBSERVABLE,
                                    dimension=SiDimension(
                                        exponents=[(f.numerator, f.denominator) for f in claim_unit_parse.dim],
                                        unit_label=item.unit.strip(),
                                    ),
                                    description=f"Claim-unit projection of {cmp_node.lhs.name}",
                                )
                            )
                            obs_drafts.append(
                                RawEquationDraft(
                                    target=cu_name,
                                    semantics="ASSIGN",
                                    expr_text=(f"({fac.numerator}/{fac.denominator}) * {cmp_node.lhs.name}"
                                               if isinstance(fac, Fraction)
                                               else render_for_sciir(_mul_factor(_Sym(name=cmp_node.lhs.name), fac))),
                                )
                            )
                        lhs_text = cu_name

            ob_id = item.id if len(cmps) == 1 else f"{item.id}_{idx_c + 1}"
            obligations.append(
                RawObligationDraft(
                    id=ob_id,
                    quantifier=_QUANT_MAP.get(item.quantifier, "FORALL"),
                    lhs_text=lhs_text,
                    comparator=_CMP_OP_STR[cmp_node.op],
                    rhs_text=rhs_text,
                    tolerance=1e-9,
                    epistemic_origin="USER_PROMPT",
                    source_text=item.predicate_expr,
                    provenance={
                        "origin": "USER_PROMPT",
                        "quote": item.source_quote,
                        "thresholds": list(thresholds),
                    },
                )
            )

    if diags:
        return ResearchLoweringResult(ok=False, diagnostics=tuple(diags), blueprint_jcs=bp_jcs, blueprint_digest=bp_digest)

    # 7. Conservation pools & archetype config
    sym_val_lookup = {s.name: s.value_expr.strip() for s in blueprint.symbols if s.value_expr.strip()}

    def _pool_num(tok: str) -> float:
        s_tok = tok.strip()
        if s_tok in sym_val_lookup:
            s_tok = sym_val_lookup[s_tok]
        return float(Fraction(s_tok))

    pool_specs: list[ConservationPoolSpec] = []
    for p in blueprint.conservation_pools:
        pool_specs.append(
            ConservationPoolSpec(
                pool_id=p.id,
                member_states=list(p.members),
                stoichiometry=[_pool_num(c) for c in p.coefficients],
                expected_total=_pool_num(p.total_expr),
            )
        )

    arch_str = analysis.research_archetype or "ALGEBRAIC_CLOSURE"
    arch_enum = Archetype(arch_str)
    horizon_override: tuple[float, float] | None = None
    if arch_enum == Archetype.ODE_PDE:
        h_lo = float(Fraction(blueprint.horizon_low.strip())) if blueprint.horizon_low.strip() else 0.0
        h_hi = float(Fraction(blueprint.horizon_high.strip())) if blueprint.horizon_high.strip() else 10.0
        horizon_override = (h_lo, h_hi)
        config: Any = OdePdeConfig(
            t_span=(h_lo, h_hi),
            rtol=cfg_vals.get("rel_tol", 1e-6),
            atol=cfg_vals.get("abs_tol", 1e-9),
            sample_points=min(4096, max(200, min_steps or 200)),
        )
    elif arch_enum == Archetype.MONTE_CARLO:
        config = MonteCarloConfig(
            replicates=int(cfg_vals.get("mc_samples", 1000)),
            base_seed=int(cfg_vals.get("seed", 42)),
            confidence_alpha=float(cfg_vals.get("confidence_alpha", 0.05)),
        )
    elif arch_enum == Archetype.FIXED_POINT:
        config = FixedPointConfig(
            max_newton_iters=int(cfg_vals.get("max_iterations", 64)),
            residual_tol=float(cfg_vals.get("abs_tol", 1e-10)),
        )
    elif arch_enum == Archetype.PARAM_SWEEP:
        config = ParamSweepConfig(points_per_axis=int(cfg_vals.get("grid_points", 25)))
    else:
        config = AlgebraicClosureConfig()

    # 8. Assumptions ledger
    assumptions: list[AssumptionEntry] = [
        AssumptionEntry(
            id=a.id,
            statement=f"{a.symbol_or_eq_ref}: {a.assumption_text}",
            source=a.justification or "NL_LEDGER",
            falsifiable_impact="",
        )
        for a in blueprint.assumptions_ledger
    ]
    for idx_n, note in enumerate(ledger_notes):
        assumptions.append(
            AssumptionEntry(
                id=f"compiler_nl_{idx_n + 1}",
                statement=note,
                source="COMPILER_NL",
                falsifiable_impact="",
            )
        )
    for idx_u, conv in enumerate(unit_conversions):
        assumptions.append(
            AssumptionEntry(
                id=f"compiler_unit_{idx_u + 1}",
                statement=f"Unit scale conversion on {conv['target']}: {conv['factors']}",
                source="COMPILER_NL",
                falsifiable_impact="Exact rational unit conversion factor",
            )
        )

    table = FrozenSymbolTable(
        ir_id=ir_id,
        domain=ScientificDomain(blueprint.scientific_domain),
        archetype=arch_enum,
        symbols=symbol_decls,
        conservation_pools=pool_specs,
        assumptions_ledger=assumptions,
    ).assign_canonical_slot_indices()
    # every random call site without an explicit stream gets its own (stream 0 is shared otherwise: independent draws would couple)
    from hypo_verify.nl.draw_streams import assign_draw_streams

    drafts = [*let_drafts, *dyn_drafts, *obs_drafts]
    for draft, text in zip(drafts, assign_draw_streams([d.expr_text for d in drafts])):
        draft.expr_text = text
    body = ModelBodyDraft(
        config=config,
        let_bindings=let_drafts,
        dynamics_or_residuals=dyn_drafts,
        observables=obs_drafts,
        obligations=obligations,
    )

    # Cross-check with existing `derive_archetype` (Section 5.4)
    derived_arch, _ = derive_archetype(table, draft=body)
    if derived_arch != arch_enum:
        table = table.model_copy(update={"archetype": derived_arch})

    outcome = scope_check_and_lower(table, body, user_prompt=user_prompt, check_dimensions=True)
    if not outcome.ok or outcome.sci_ir is None:
        rust_diags = [
            DiagnosticItem(
                error_code="E_DIMENSIONAL_MISMATCH"
                if "DIMENSION" in str(d.get("code", "")).upper()
                else "E_CONTRACT_VIOLATION",
                offending_collection="equations",
                offending_id=str(d.get("field", "root")),
                math_explanation=f"{d.get('code', 'SCOPE_CHECK')}: {d.get('message', '')}",
                valid_options=[],
            )
            for d in outcome.diagnostics
        ]
        return ResearchLoweringResult(
            ok=False,
            diagnostics=tuple(rust_diags),
            blueprint_jcs=bp_jcs,
            blueprint_digest=bp_digest,
        )

    sealed = seal_sciir_ihcg(outcome.sci_ir)
    # the research-side lowering refuses these too, but only here can the repair loop still answer them
    if reductions := trajectory_reduction_diagnostics(sealed.ir):
        return ResearchLoweringResult(
            ok=False,
            diagnostics=tuple(DiagnosticItem(
                error_code="E_INVALID_FUNCTIONAL_SPEC", offending_collection="functionals", offending_id=str(d.symbol),
                math_explanation=f"{d.code}: {d.message}", valid_options=[]) for d in reductions),
            blueprint_jcs=bp_jcs,
            blueprint_digest=bp_digest,
        )
    analyses_out = tuple(a.model_dump(mode="json") for a in blueprint.analyses)
    return ResearchLoweringResult(
        ok=True,
        diagnostics=(),
        sealed=sealed,
        blueprint_jcs=bp_jcs,
        blueprint_digest=bp_digest,
        horizon_override=horizon_override,
        min_steps=min_steps,
        analyses=analyses_out,
        unit_conversions=tuple(unit_conversions),
    )
