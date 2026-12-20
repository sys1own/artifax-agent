"""Level 3: cross-model physics and conservation residual gate (Layer 3, zero LLM).

The staged candidate SystemModelIR is compiled into the native simulator and must first pass the 32-point
differential parity check against the isolated Python oracle (L3_DIFFERENTIAL_PARITY_FAILED). Then 64 stratified
(Latin hypercube, SplitMix64-seeded) probe points over the locked design box are evaluated against:

* overlapping observables: another active component producing the same port name with the same Q^7 dimension must
  agree within 2 % relative (L3_CROSS_MODEL_CONTRADICTION, with the exact discrepancy profile and worst witness);
* TaskSpec.monotonicity_invariants: central finite-difference sign of d(output)/d(design input)
  (L3_MONOTONICITY_SIGN_VIOLATION);
* TaskSpec.conservation_laws: mass balance <= 1e-9, First-Law balance <= rel_tolerance, Second-Law entropy
  generation >= 0, efficiency <= Carnot 1 - Tc/Th (L3_CONSERVATION_LAW_VIOLATED).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from ..composition.rhs_expr import canonical_expr_key, eval_rhs_ast, rhs_ast, rhs_symbols
from ..composition.slot_roles import is_producing_port
from ..schemas.system_ir import CONSTRAINT, OBJECTIVE, SlotRole, SystemModelIR
from ..schemas.task_spec import ConservationLawCheck, TaskSpec
from ..sim.cargo_driver import build_simulator, run_simulator
from ..sim.differential import DifferentialReport, SplitMix64, differential_check
from ..sim.py_oracle import write_oracle
from .gate_l1_static import LevelResult

__all__ = ["L3Outcome", "check_l3", "lhs_points", "probe", "observable_discrepancy", "conservation_residuals",
           "monotonicity_violations", "metric_definition_mismatches", "governing_equation_mismatches",
           "DISCREPANCY_TOL", "DEFINITION_EQUIV_TOL", "MASS_BALANCE_TOL", "N_PROBES"]

N_PROBES = 64
DISCREPANCY_TOL = 0.02
DEFINITION_EQUIV_TOL = 1e-3
MASS_BALANCE_TOL = 1e-9
_FD_REL_STEP = 1e-6


@dataclass
class L3Outcome:
    result: LevelResult
    binary: Path | None = None
    diff: DifferentialReport | None = None
    max_discrepancy: float | None = None
    max_conservation_residual: float | None = None
    worst_witness: dict[str, float] | None = None
    profile: list[dict[str, Any]] = field(default_factory=list)


def unit_prefix_hint(actual: float, expected: float) -> str:
    """When the computed value is the locked value times an exact power of ten (|k| >= 1), the model was built in a different
    unit prefix (m vs um, Pa vs MPa): say so, with the factor, instead of leaving only a 100 % mismatch."""
    try:
        if actual == 0.0 or expected == 0.0 or (actual > 0) != (expected > 0):
            return ""
        k = math.log10(abs(actual / expected))
    except (ValueError, ZeroDivisionError, OverflowError):
        return ""
    if abs(k) >= 0.999 and abs(k - round(k)) < 1e-6:
        return (f"; the computed value is the locked value x 1e{int(round(k))}: an exact power of ten means a unit-prefix error "
                "(a scaled-unit model must convert its output back to the locked unit exactly)")
    return ""


def lhs_points(ir: SystemModelIR, n: int = N_PROBES, seed: int | None = None) -> list[list[float]]:
    """Latin hypercube over the design box: one point per stratum per axis, strata shuffled by SplitMix64."""
    rng = SplitMix64((int(ir.model_blake3[16:32], 16) if seed is None else seed) ^ 0x4C3)
    cols = []
    for d in ir.design_variables:
        perm = list(range(n))
        for i in range(n - 1, 0, -1):  # Fisher-Yates
            j = rng.next_u64() % (i + 1)
            perm[i], perm[j] = perm[j], perm[i]
        cols.append([d.lo + (perm[k] + rng.next_f64()) / n * (d.hi - d.lo) for k in range(n)])
    return [[c[k] for c in cols] for k in range(n)]


def probe(binary: Path, points: Sequence[Sequence[float]]) -> list[dict[str, Any]]:
    return run_simulator(binary, {"cmd": "probe", "points": [list(p) for p in points]})["results"]


def _value(res: dict[str, Any], ref: str) -> float:
    """Resolve 'comp.port', an objective/constraint id, or a design variable name from one probe result."""
    for table in ("ports", "objectives", "constraints", "design"):
        v = (res.get(table) or {}).get(ref)
        if v is not None:
            return float(v)
    return math.nan


def _design_dict(ir: SystemModelIR, pt: Sequence[float]) -> dict[str, float]:
    return {d.name: float(x) for d, x in zip(ir.design_variables, pt)}


def _probe_env(ir: SystemModelIR, pt: Sequence[float], r: dict[str, Any]) -> dict[str, float]:
    """Build symbol -> float environment for one converged probe point (constants, design vars, unique outputs)."""
    env: dict[str, float] = {n: float(v[0]) for n, v in ir.global_constants.items()}
    env.update(_design_dict(ir, pt))
    port_counts: dict[str, int] = {}
    port_vals: dict[str, float] = {}
    for c in ir.components:
        for p in c.ports:
            if is_producing_port(p.role):
                ref = f"{c.component_id}.{p.name}"
                val = _value(r, ref)
                if math.isfinite(val):
                    env[ref] = val
                    port_counts[p.name] = port_counts.get(p.name, 0) + 1
                    port_vals[p.name] = val
    for pname, count in port_counts.items():
        if count == 1 and pname not in env:
            env[pname] = port_vals[pname]
    return env


_canonical_expr_key = canonical_expr_key

def superseded_metric_definition_exprs(parent_ir: SystemModelIR | None, supersedes: str | None) -> dict[str, frozenset[str]]:
    """Map a superseded component's produced port -> structural keys of the classical assignment laws it encoded.

    Some goals state a classical law where a metric definition would normally live. Superseding the classical component
    must replace that same law even when INIT_LOCK carried it in `definition_expr`; every non-matching locked definition
    remains enforced exactly.
    """
    if not parent_ir or not supersedes:
        return {}
    old = parent_ir.get_component(supersedes)
    if old is None:
        return {}
    out: dict[str, set[str]] = {}
    for eq in old.equations:
        if eq.get("kind") == "assign" and eq.get("target") and eq.get("expr") is not None:
            out.setdefault(str(eq["target"]), set()).add(_canonical_expr_key(eq["expr"]))
    return {k: frozenset(v) for k, v in out.items()}


def metric_definition_mismatches(task: TaskSpec, ir: SystemModelIR, points, results,
                                 *, tol: float = DEFINITION_EQUIV_TOL,
                                 superseded_law_exprs: dict[str, frozenset[str]] | None = None) -> list[dict[str, Any]]:
    """Verify every bound objective/constraint carrying a locked definition_expr matches it across the LHS probes."""
    wire_to_obj = {w.dst_port: w for w in ir.wires if w.dst_component == OBJECTIVE}
    wire_to_con = {w.dst_port: w for w in ir.wires if w.dst_component == CONSTRAINT}
    checks: list[tuple[str, str, str, str, Any]] = []
    for o in task.objectives:
        if o.definition_expr and o.objective_id in wire_to_obj:
            checks.append(("objective", o.objective_id, o.metric_port, o.definition_expr, wire_to_obj[o.objective_id]))
    for k in task.constraints:
        if k.definition_expr and k.constraint_id in wire_to_con:
            checks.append(("constraint", k.constraint_id, k.metric_port, k.definition_expr, wire_to_con[k.constraint_id]))
    if not checks:
        return []
    superseded_law_exprs = superseded_law_exprs or {}
    failures: list[dict[str, Any]] = []
    for kind, mid, metric_port, expr_text, wire in checks:
        ast = rhs_ast(expr_text)
        if (ir.epistemic_scope == "CONDITIONAL_SHBT_MODEL"
                and _canonical_expr_key(ast) in superseded_law_exprs.get(metric_port, frozenset())):
            continue
        syms = rhs_symbols(expr_text)
        worst_rel, worst_wit, worst_pair = 0.0, None, None
        for pt, r in zip(points, results):
            if r.get("status") not in (None, "CertifiedInDomain", "UnverifiedExtrapolation", "OK"):
                continue
            env = _probe_env(ir, pt, r)
            if not all(s in env for s in syms):
                continue
            expected = eval_rhs_ast(ast, env)
            if kind == "objective":
                actual = _value(r, mid)
            else:
                src_ref = f"{wire.src_component}.{wire.src_port}" if not wire.src_component.startswith("$") else wire.src_port
                raw_actual = env.get(src_ref, _value(r, src_ref))
                actual = wire.unit_scale * raw_actual + wire.unit_offset if math.isfinite(raw_actual) else math.nan
            if not (math.isfinite(actual) and math.isfinite(expected)):
                continue
            rel = abs(actual - expected) / max(abs(expected), 1e-12)
            if rel > worst_rel:
                worst_rel = rel
                worst_pair = (actual, expected)
                worst_wit = {**_design_dict(ir, pt), f"actual_{mid}": actual, f"expected_{mid}": expected}
        if worst_rel > tol and worst_pair is not None:
            failures.append({
                "kind": kind, "metric_id": mid, "definition_expr": expr_text,
                "actual": worst_pair[0], "expected": worst_pair[1],
                "max_rel_discrepancy": worst_rel, "tolerance": tol, "witness": worst_wit,
            })
    return failures


def governing_equation_mismatches(task: TaskSpec, ir: SystemModelIR, points, results, *,
                                  superseded_law_exprs: dict[str, frozenset[str]] | None = None) -> list[dict[str, Any]]:
    """Verify every locked governing_equations equality lhs_expr == rhs_expr on converged LHS probe states.

    AUTO_FRONTIER/conditional SHBT supersession is the one explicit exception, and it is exact: only a bare-symbol
    locked equality whose RHS is structurally the same assignment law encoded by the superseded classical component is
    replaced. Every other governing equality, constraint, metric definition, constant and box remains enforced.
    """
    eqs = getattr(task, "governing_equations", ()) or ()
    if not eqs:
        return []
    failures: list[dict[str, Any]] = []
    superseded_law_exprs = superseded_law_exprs or {}
    for eq in eqs:
        lhs_ast, rhs_node = rhs_ast(eq.lhs_expr), rhs_ast(eq.rhs_expr)
        if (ir.epistemic_scope == "CONDITIONAL_SHBT_MODEL" and lhs_ast.get("kind") == "sym"
                and _canonical_expr_key(rhs_node) in superseded_law_exprs.get(str(lhs_ast.get("name")), frozenset())):
            continue
        syms = rhs_symbols(eq.lhs_expr) | rhs_symbols(eq.rhs_expr)
        worst_rel, worst_wit, worst_pair = 0.0, None, None
        for pt, r in zip(points, results):
            if r.get("status") not in (None, "CertifiedInDomain", "UnverifiedExtrapolation", "OK"):
                continue
            env = _probe_env(ir, pt, r)
            if not all(s in env for s in syms):
                continue
            lv, rv = eval_rhs_ast(lhs_ast, env), eval_rhs_ast(rhs_node, env)
            if not (math.isfinite(lv) and math.isfinite(rv)):
                continue
            rel = abs(lv - rv) / max(abs(lv), abs(rv), 1e-12)
            if rel > worst_rel:
                worst_rel = rel
                worst_pair = (lv, rv)
                worst_wit = {**_design_dict(ir, pt), "lhs": lv, "rhs": rv}
        if worst_rel > eq.rel_tolerance and worst_pair is not None:
            failures.append({
                "equation_id": eq.equation_id, "lhs_expr": eq.lhs_expr, "rhs_expr": eq.rhs_expr,
                "lhs": worst_pair[0], "rhs": worst_pair[1],
                "max_rel_residual": worst_rel, "tolerance": eq.rel_tolerance, "witness": worst_wit,
            })
    return failures


def _overlaps(ir: SystemModelIR, candidate_id: str) -> list[tuple[str, str, str]]:
    """(port, candidate ref, other ref) pairs of identically named, identically dimensioned producing ports."""
    cand = ir.get_component(candidate_id)
    pairs = []
    for p in cand.ports_with_role(SlotRole.OUTPUT_PORT):
        for other in ir.components:
            if other.component_id == candidate_id:
                continue
            q = other.port(p.name)
            if q is not None and q.role == SlotRole.OUTPUT_PORT and tuple(q.si_dim_q7) == tuple(p.si_dim_q7):
                pairs.append((p.name, f"{candidate_id}.{p.name}", f"{other.component_id}.{p.name}"))
    return pairs


def observable_discrepancy(ir: SystemModelIR, candidate_id: str, points, results):
    worst, witness, profile = 0.0, None, []
    for name, a_ref, b_ref in _overlaps(ir, candidate_id):
        port_worst, port_wit = 0.0, None
        for pt, r in zip(points, results):
            a, b = _value(r, a_ref), _value(r, b_ref)
            if not (math.isfinite(a) and math.isfinite(b)):
                continue
            rel = abs(a - b) / max(abs(b), 1e-300)
            if rel > port_worst:
                port_worst, port_wit = rel, {**_design_dict(ir, pt), a_ref: a, b_ref: b}
        profile.append({"port": name, "candidate": a_ref, "active": b_ref, "max_rel_discrepancy": port_worst,
                        "witness": port_wit})
        if port_worst > worst:
            worst, witness = port_worst, port_wit
    return worst, witness, profile


def _law_residual(law: ConservationLawCheck, r: dict[str, Any]) -> float:
    ins = [_value(r, p) for p in law.inlet_ports]
    outs = [_value(r, p) for p in law.outlet_ports]
    if not all(math.isfinite(v) for v in ins + outs):
        return math.nan
    if law.kind in ("MASS_BALANCE", "FIRST_LAW_ENERGY"):
        s_in, s_out = sum(ins), sum(outs)
        return abs(s_out - s_in) / max(abs(s_in), abs(s_out), 1e-300)
    if law.kind == "SECOND_LAW_ENTROPY":  # generation = out - in must be >= 0; residual = deficit
        s_in, s_out = sum(ins), sum(outs)
        return max(0.0, (s_in - s_out) / max(abs(s_in), 1e-300))
    # CARNOT_EFFICIENCY: inlet_ports = (T_hot, T_cold), outlet_ports = (eta, ...); excess over 1 - Tc/Th
    t_hot, t_cold = ins[0], ins[1]
    bound = 1.0 - t_cold / t_hot
    return max(0.0, max(outs) - bound)


def _law_tolerance(law: ConservationLawCheck) -> float:
    if law.kind == "MASS_BALANCE":
        return MASS_BALANCE_TOL
    if law.kind == "FIRST_LAW_ENERGY":
        return law.rel_tolerance
    return 1e-12  # Second-Law / Carnot are inequalities: only round-off is tolerated


def conservation_residuals(task: TaskSpec, ir: SystemModelIR, points, results):
    worst_excess, worst_res, witness, failures = 0.0, 0.0, None, []
    for law in task.conservation_laws:
        tol = _law_tolerance(law)
        for pt, r in zip(points, results):
            res = _law_residual(law, r)
            if not math.isfinite(res):
                continue
            worst_res = max(worst_res, res)
            if res > tol and res - tol > worst_excess:
                worst_excess, witness = res - tol, _design_dict(ir, pt)
                failures.append({"law_id": law.law_id, "kind": law.kind, "residual": res, "tolerance": tol})
    return worst_res, witness, failures


def monotonicity_violations(task: TaskSpec, ir: SystemModelIR, binary: Path, points) -> list[dict[str, Any]]:
    if not task.monotonicity_invariants:
        return []
    names = [d.name for d in ir.design_variables]
    out = []
    for inv in task.monotonicity_invariants:
        if inv.input_tag not in names:
            out.append({"invariant": inv.model_dump(), "reason": "UNKNOWN_INPUT"})
            continue
        j = names.index(inv.input_tag)
        dv = ir.design_variables[j]
        h = _FD_REL_STEP * (dv.hi - dv.lo)
        batch = []
        for pt in points:
            xp, xm = list(pt), list(pt)
            xp[j] = min(dv.hi, pt[j] + h)
            xm[j] = max(dv.lo, pt[j] - h)
            batch += [xp, xm]
        res = probe(binary, batch)
        for k, pt in enumerate(points):
            yp, ym = _value(res[2 * k], inv.output_tag), _value(res[2 * k + 1], inv.output_tag)
            dx = batch[2 * k][j] - batch[2 * k + 1][j]
            if not (math.isfinite(yp) and math.isfinite(ym)) or dx <= 0:
                continue
            d = (yp - ym) / dx
            noise = 1e-9 * max(1.0, abs(yp), abs(ym)) / dx
            if (inv.expected_sign == "NON_NEGATIVE" and d < -noise) or (inv.expected_sign == "NON_POSITIVE" and d > noise):
                out.append({"output": inv.output_tag, "input": inv.input_tag, "expected": inv.expected_sign,
                            "derivative": d, "witness": _design_dict(ir, pt)})
                break
    return out


def check_l3(ir: SystemModelIR, candidate_id: str, task: TaskSpec, *, build_dir: Path, oracle_dir: Path,
             target_dir: Path | None = None, n_probes: int = N_PROBES,
             supersedes: str | None = None, parent_ir: SystemModelIR | None = None) -> L3Outcome:
    binary = build_simulator(ir, build_dir, target_dir=target_dir).binary
    diff = differential_check(ir, binary, write_oracle(ir, oracle_dir))
    if not diff.passed:
        return L3Outcome(LevelResult(False, "L3_DIFFERENTIAL_PARITY_FAILED",
                                     f"native/oracle parity {diff.status_parity}/{diff.points}, "
                                     f"max rel err {diff.max_rel_err:.3g}", {"mismatches": diff.mismatches[:8]}),
                         binary, diff)
    points = lhs_points(ir, n_probes)
    results = probe(binary, points)
    disc, wit, profile = observable_discrepancy(ir, candidate_id, points, results)
    cons, cons_wit, cons_fail = conservation_residuals(task, ir, points, results)
    out = L3Outcome(LevelResult(True, None, f"{n_probes} probes consistent"), binary, diff,
                    disc if profile else None, cons if task.conservation_laws else None, wit, profile)
    if disc > DISCREPANCY_TOL:
        worst = max(profile, key=lambda p: p["max_rel_discrepancy"])
        a, b = wit[worst["candidate"]], wit[worst["active"]]
        out.result = LevelResult(False, "L3_CROSS_MODEL_CONTRADICTION",
                                 f"{worst['candidate']} vs {worst['active']}: {a - b:+.6g} ({disc:+.2%}) at "
                                 + ", ".join(f"{k}={v:.6g}" for k, v in wit.items() if "." not in k),
                                 {"profile": profile, "absolute_discrepancy": a - b})
        return out
    superseded_law_exprs = superseded_metric_definition_exprs(parent_ir, supersedes)
    def_fail = metric_definition_mismatches(task, ir, points, results,
                                            superseded_law_exprs=superseded_law_exprs)
    if def_fail:
        worst = max(def_fail, key=lambda f: f["max_rel_discrepancy"])
        out.worst_witness = worst["witness"]
        out.result = LevelResult(
            False, "L3_METRIC_DEFINITION_MISMATCH",
            f"{worst['kind']} {worst['metric_id']} computed {worst['actual']:.6g} vs locked definition "
            f"'{worst['definition_expr']}' = {worst['expected']:.6g} (rel err {worst['max_rel_discrepancy']:.2%})"
            + unit_prefix_hint(worst["actual"], worst["expected"]),
            {"failures": def_fail[:8], "witness": worst["witness"]},
        )
        return out
    gov_fail = governing_equation_mismatches(task, ir, points, results,
                                             superseded_law_exprs=superseded_law_exprs)
    if gov_fail:
        worst = max(gov_fail, key=lambda f: f["max_rel_residual"])
        out.worst_witness = worst["witness"]
        out.result = LevelResult(
            False, "L3_GOVERNING_EQUATION_MISMATCH",
            f"governing equation {worst['equation_id']} ('{worst['lhs_expr']} = {worst['rhs_expr']}') residual "
            f"{worst['max_rel_residual']:.3g} > {worst['tolerance']:.3g} (lhs={worst['lhs']:.6g}, rhs={worst['rhs']:.6g}); "
            "solve the exact equality (e.g. FIXED_POINT_STABILITY) rather than a loose envelope"
            + unit_prefix_hint(worst["lhs"], worst["rhs"]),
            {"failures": gov_fail[:8], "witness": worst["witness"]},
        )
        return out
    if cons_fail:
        worst = max(cons_fail, key=lambda f: f["residual"] - f["tolerance"])
        out.worst_witness = cons_wit
        out.result = LevelResult(False, "L3_CONSERVATION_LAW_VIOLATED",
                                 f"{worst['law_id']} ({worst['kind']}) residual {worst['residual']:.6g} > "
                                 f"{worst['tolerance']:.3g}", {"failures": cons_fail[:8], "witness": cons_wit})
        return out
    mono = monotonicity_violations(task, ir, binary, points)
    if mono:
        out.result = LevelResult(False, "L3_MONOTONICITY_SIGN_VIOLATION",
                                 f"d{mono[0].get('output')}/d{mono[0].get('input')} violates "
                                 f"{mono[0].get('expected')}", {"violations": mono})
        return out
    if task.physics_profile != "STANDARD" and (
        task.physics_profile == "SHBT_EXTENDED" or ir.epistemic_scope == "CONDITIONAL_SHBT_MODEL"
    ):
        from ..extensions.shbt.loader import load_shbt_pack
        from ..extensions.shbt.no_go_gate import check_shbt_no_go_l3

        ok, code, summary, details = check_shbt_no_go_l3(ir, points, results, load_shbt_pack())
        if not ok:
            out.worst_witness = details.get("witness")
            out.result = LevelResult(False, code, summary, details)
    return out
