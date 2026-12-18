"""Deterministic SHBT regime compatibility (L1) and no-go invariant (L3) gates (Layer 3, zero LLM).

Strictly invoked ONLY when `TaskSpec.physics_profile != "STANDARD"`.
Never imports `control` or `llm`.
"""
from __future__ import annotations

import math
from fractions import Fraction
from typing import Any, Mapping, Sequence

from hypo_verify.ir.expr_ast import Binary, Call, Const, Expr, Sym, Unary, parse_expr

from ...schemas.system_ir import SystemModelIR
from .loader import ShbtPack

__all__ = ["check_shbt_regime_l1", "check_shbt_no_go_l3"]

_DEFAULT_PHYSICS_CONSTANTS: dict[str, float] = {
    "kB_ln2": 1.380649e-23 * math.log(2.0),
}
_INEQ_TOL = 1e-12


def _eval_expr(node: Expr, env: Mapping[str, float]) -> float:
    if isinstance(node, Const):
        return float(Fraction(int(node.num), int(node.den)))
    if isinstance(node, Sym):
        return float(env[node.name])
    if isinstance(node, Unary):
        v = _eval_expr(node.arg, env)
        if node.op == "neg":
            return -v
        raise ValueError(f"unsupported unary op {node.op}")
    if isinstance(node, Binary):
        a = _eval_expr(node.lhs, env)
        b = _eval_expr(node.rhs, env)
        if node.op == "add":
            return a + b
        if node.op == "sub":
            return a - b
        if node.op == "mul":
            return a * b
        if node.op == "div":
            return a / b
        if node.op == "pow":
            return a ** b
        raise ValueError(f"unsupported binary op {node.op}")
    if isinstance(node, Call):
        args = [_eval_expr(a, env) for a in node.args]
        fn = node.fn
        if fn == "abs":
            return abs(args[0])
        if fn == "exp":
            return math.exp(args[0])
        if fn in ("log", "ln"):
            return math.log(args[0])
        if fn == "log10":
            return math.log10(args[0])
        if fn == "sqrt":
            return math.sqrt(args[0])
        if fn == "min":
            return min(args)
        if fn == "max":
            return max(args)
        if fn == "pow":
            return args[0] ** args[1]
        raise ValueError(f"unsupported call {fn}")
    raise ValueError(f"unsupported node {type(node)}")


def _collect_constants(ir: SystemModelIR) -> dict[str, float]:
    vals: dict[str, float] = {k: float(v[0]) for k, v in ir.global_constants.items()}
    for c in ir.components:
        for k, v in c.constants.items():
            vals.setdefault(k, float(v[0]))
    return vals


def check_shbt_regime_l1(
    ir: SystemModelIR,
    candidate_id: str,
    pack: ShbtPack,
    *,
    supersedes: str | None = None,
) -> tuple[bool, str | None, str, dict[str, Any]]:
    """Level 1 SHBT regime compatibility & CRT ring separation check -> L1_SHBT_REGIME_CONFLICT."""
    consts = _collect_constants(ir)
    comp_ids = {c.component_id for c in ir.components}
    active_tiers = {c.component_id: c.regime_tier for c in ir.components if c.regime_tier}

    for rule in pack.regime_rules:
        if rule.kind == "CRT_RING_LOCK":
            for sym_a, sym_b in rule.conflict_constants:
                # 1. Both symbols present with conflated (equal) values
                if sym_a in consts and sym_b in consts:
                    va, vb = consts[sym_a], consts[sym_b]
                    if abs(va - vb) <= 1e-9 * max(1.0, abs(va), abs(vb)):
                        return (
                            False,
                            "L1_SHBT_REGIME_CONFLICT",
                            f"{rule.rule_id}: {sym_a} ({va}) conflated with {sym_b} ({vb})",
                            {"rule_id": rule.rule_id, "symbols": [sym_a, sym_b]},
                        )
                # 2. Either symbol assigned the canonical value of the OTHER ring/ratio
                ref_a = pack.constants.get(sym_a)
                ref_b = pack.constants.get(sym_b)
                if ref_a is not None and ref_b is not None:
                    if sym_a in consts and abs(consts[sym_a] - ref_b.value_f64) <= 1e-9 * max(1.0, abs(ref_b.value_f64)):
                        return (
                            False,
                            "L1_SHBT_REGIME_CONFLICT",
                            f"{rule.rule_id}: {sym_a} set to {sym_b}'s canonical value {ref_b.value_f64}",
                            {"rule_id": rule.rule_id, "symbol": sym_a},
                        )
                    if sym_b in consts and abs(consts[sym_b] - ref_a.value_f64) <= 1e-9 * max(1.0, abs(ref_a.value_f64)):
                        return (
                            False,
                            "L1_SHBT_REGIME_CONFLICT",
                            f"{rule.rule_id}: {sym_b} set to {sym_a}'s canonical value {ref_a.value_f64}",
                            {"rule_id": rule.rule_id, "symbol": sym_b},
                        )

        elif rule.kind == "TIER_COMPATIBILITY":
            tiers_present = set(active_tiers.values())
            for tier_a, tier_b in rule.incompatible_tiers:
                if tier_a in tiers_present and tier_b in tiers_present:
                    if rule.supersession_override_allowed and supersedes is not None:
                        continue
                    return (
                        False,
                        "L1_SHBT_REGIME_CONFLICT",
                        f"{rule.rule_id}: incompatible SHBT regimes {tier_a} and {tier_b} active together",
                        {"rule_id": rule.rule_id, "tiers": [tier_a, tier_b], "candidate": candidate_id},
                    )

        elif rule.kind == "MUTUAL_EXCLUSION":
            for a_id, b_id in rule.forbidden_pairs:
                has_a = any(cid == a_id or cid.startswith(a_id) for cid in comp_ids)
                has_b = any(cid == b_id or cid.startswith(b_id) for cid in comp_ids)
                if has_a and has_b:
                    if rule.supersession_override_allowed and supersedes is not None:
                        continue
                    return (
                        False,
                        "L1_SHBT_REGIME_CONFLICT",
                        f"{rule.rule_id}: mutually exclusive SHBT models {a_id} and {b_id} active together",
                        {"rule_id": rule.rule_id, "pair": [a_id, b_id]},
                    )

    return True, None, "SHBT regime compatibility verified", {}


def _resolve_port_value(res: Mapping[str, Any], port_name: str) -> float | None:
    for table in ("ports", "objectives", "constraints", "design"):
        d = res.get(table) or {}
        if port_name in d and d[port_name] is not None:
            return float(d[port_name])
        # Also match "<comp>.<port_name>"
        suffix = "." + port_name
        for k, v in d.items():
            if k.endswith(suffix) and v is not None:
                return float(v)
    return None


def _holds(val: float, comparator: str, threshold: float) -> bool:
    tol = _INEQ_TOL * abs(threshold)
    if comparator == "<=":
        return val <= threshold + tol
    if comparator == "<":
        return val < threshold
    if comparator == ">=":
        return val >= threshold - tol
    if comparator == ">":
        return val > threshold
    if comparator == "==":
        return abs(val - threshold) <= max(tol, _INEQ_TOL)
    raise ValueError(f"unknown comparator {comparator}")


def check_shbt_no_go_l3(
    ir: SystemModelIR,
    points: Sequence[Sequence[float]],
    results: Sequence[Mapping[str, Any]],
    pack: ShbtPack,
) -> tuple[bool, str | None, str, dict[str, Any]]:
    """Level 3 SHBT No-Go invariant check over 64 probe points -> L3_SHBT_NO_GO_VIOLATED."""
    if not results:
        return True, None, "no probe results", {}

    base_consts = {**_DEFAULT_PHYSICS_CONSTANTS, **_collect_constants(ir)}
    for inv in pack.no_go_invariants:
        # Check whether all required ports for this invariant are present in the probe output
        probe0 = results[0]
        if not all(_resolve_port_value(probe0, p) is not None for p in inv.applies_to_ports):
            continue
        expr = parse_expr(inv.predicate_expr)
        for pt, res in zip(points, results):
            env: dict[str, float] = dict(base_consts)
            missing = False
            for var in inv.variables:
                if var in env and var not in inv.applies_to_ports:
                    continue
                val = _resolve_port_value(res, var)
                if val is None or not math.isfinite(val):
                    missing = True
                    break
                env[var] = val
            if missing:
                continue
            lhs = _eval_expr(expr, env)
            if not math.isfinite(lhs) or not _holds(lhs, inv.comparator, inv.threshold):
                witness = {d.name: float(x) for d, x in zip(ir.design_variables, pt)}
                for p in inv.applies_to_ports:
                    v = _resolve_port_value(res, p)
                    if v is not None:
                        witness[p] = v
                return (
                    False,
                    "L3_SHBT_NO_GO_VIOLATED",
                    f"{inv.invariant_id} violated: {inv.predicate_expr} = {lhs:.6g} fails {inv.comparator} {inv.threshold:.6g}",
                    {"invariant_id": inv.invariant_id, "value": lhs, "threshold": inv.threshold, "witness": witness},
                )

    return True, None, "SHBT No-Go invariants satisfied", {}
