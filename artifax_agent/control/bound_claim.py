"""Deterministic physical-bound claims for Tier-5 bottlenecks (Layer 4, zero LLM).

A certified optimality bound of an objective must be a claim about the *feasible* design set, not the whole design box:
the best certified design usually sits on a hard constraint, so an unconstrained box-wide claim `J >= best - delta`
(MINIMIZE) or `J <= best + delta` (MAXIMIZE) is generally false and Falsum rightly falsifies it. The claim built here is

    for every design in the locked box:   max( gJ, u_1, ..., u_n ) >= 0

where gJ = J - L (MINIMIZE) or U - J (MAXIMIZE) is the signed distance to the bound and u_i = -slack_i is
the violation of hard constraint i (slack_i >= 0 iff it holds). If every constraint holds all u_i <= 0, so the
claim is exactly "J >= L" (respectively "J <= U") on the feasible set; if one is violated u_i > 0 and the claim holds
vacuously. The claim is sign-based, so it is invariant to the (positive) scale of each term; every quantity is therefore stated
as a bare SI number (the composed expressions already inline every constant, so no unit bookkeeping survives) and
constraints with different physical units combine without any unit coercion. Both polarities share this one construction.
"""
from __future__ import annotations

import itertools
from functools import reduce
from typing import Any, Iterator

from hypo_verify.ir.expr_ast import render_expr

from ..composition.system_ir import expr_of
from ..consistency.gate_l2_domain import output_expression
from ..consistency.infeasibility import constraint_slack_expression
from ..schemas.system_ir import OBJECTIVE, SystemModelIR
from ..schemas.task_spec import ObjectiveSpec, TaskSpec

__all__ = ["build_bound_form"]


_SAFE_INT = 2 ** 53 - 1  # RFC 8785 (JCS) exact-integer range; Falsum canonicalises every form it receives


def _externalise_big_constants(node: Any, params: list[dict[str, Any]], seen: dict[tuple[str, str], str]) -> Any:
    """Replace rational constants whose numerator/denominator exceed the JCS-safe integer range (a decimal literal such as
    5.670374419e-8 is the exact rational 5670374419/10^17) by a named dimensionless `parameters` entry holding the decimal
    float, so the rendered expression never contains an unrepresentable integer."""
    if isinstance(node, dict):
        if node.get("kind") == "const":
            num, den = int(node["num"]), int(node.get("den", 1))
            if abs(num) > _SAFE_INT or abs(den) > _SAFE_INT:
                key = (str(num), str(den))
                if key not in seen:
                    seen[key] = f"kc{len(seen)}"
                    params.append({"name": seen[key], "unit": "1", "value": repr(num / den), "sign": "unspecified",
                                   "origin": "user_explicit"})
                return {"kind": "sym", "name": seen[key]}
            return node
        return {k: _externalise_big_constants(v, params, seen) for k, v in node.items()}
    if isinstance(node, list):
        return [_externalise_big_constants(v, params, seen) for v in node]
    return node


def _neg(expr: dict[str, Any]) -> dict[str, Any]:
    return {"kind": "unary", "op": "neg", "arg": expr}


def _max_chain(parts: list[str]) -> str:
    """max() is binary in invar.expr.v1: fold the operands right-to-left."""
    out = parts[-1]
    for p in reversed(parts[:-1]):
        out = f"max({p}, {out})"
    return out


def operand_orders(form: dict[str, Any], limit: int = 12) -> Iterator[dict[str, Any]]:
    """The same bound claim with the operands of its closing `max()` chain reordered and regrouped. `max` is commutative
    and associative, so every variant states exactly the same claim; the verifier's symbolic audit accepts some spellings
    of it and not others, which a local dry run can tell before anything is submitted."""
    closing = form["formulas"][-1]
    names = [f["name"] for f in form["formulas"][1:-1]]
    if len(names) < 3 or closing["expr"] != _max_chain(names):
        return
    spellings = (_max_chain(list(order)) if right else reduce(lambda a, b: f"max({a}, {b})", order)
                 for order in itertools.permutations(names) for right in (True, False))
    for expr in itertools.islice((e for e in spellings if e != closing["expr"]), limit - 1):
        yield {**form, "formulas": [*form["formulas"][:-1], {**closing, "expr": expr}]}


def build_bound_form(task: TaskSpec, ir: SystemModelIR, obj: ObjectiveSpec, bound: float,
                     op: str) -> dict[str, Any] | None:
    """invar.form.sweep.v1 payload certifying `obj <op> bound` over the feasible set, or None when the objective or a
    hard constraint has no algebraic closure over the design variables (the bound is then not composable)."""
    src = next((w for w in ir.wires if w.dst_component == OBJECTIVE and w.dst_port == obj.objective_id), None)
    jexpr = output_expression(ir, src.src_component, src.src_port) if src else None
    if jexpr is None:
        return None
    name = "J_" + obj.objective_id
    searched = [{"name": d.name, "unit": "1", "low": repr(d.lo), "high": repr(d.hi)} for d in ir.design_variables]
    box_text = ", ".join(f"{d.name} in [{d.lo!r}, {d.hi!r}]" for d in ir.design_variables)
    big: list[dict[str, Any]] = []
    seen: dict[tuple[str, str], str] = {}
    jexpr = _externalise_big_constants(jexpr, big, seen)
    form: dict[str, Any] = {
        "schema_version": "invar.form.sweep.v1", "scientific_domain": "PHYSICS_THERMO",
        "problem_summary": f"certified {'floor' if op == '>=' else 'ceiling'} of {obj.objective_id} over the feasible designs",
        "quantifier": "forall_domain", "parameters": [], "searched": searched,
        "formulas": [{"name": name, "unit": "1", "expr": render_expr(expr_of(jexpr))}],
        "extrema": [], "claim_unit": "1",
    }
    if not task.constraints:  # nothing to restrict: the plain box-wide claim is exact
        form["parameters"] = big
        form["conditions"] = [{"lhs": name, "op": op, "rhs": repr(bound)}]
        form["source_quote"] = f"For every {box_text}, {name} {op} {bound!r}"
        return form
    gname = "g_" + obj.objective_id
    gsrc = f"({name} - {bound!r})" if op == ">=" else f"({bound!r} - {name})"
    parts = [gname]
    formulas = [form["formulas"][0], {"name": gname, "unit": "1", "expr": gsrc, "origin": "user_explicit"}]
    for k in task.constraints:
        got = constraint_slack_expression(ir, task, k)
        if got is None:
            return None
        slack, _strict = got
        slack = _externalise_big_constants(slack, big, seen)
        v = f"v_{k.constraint_id}"
        formulas.append({"name": v, "unit": "1", "expr": render_expr(expr_of(_neg(slack))), "origin": "user_explicit"})
        parts.append(v)
    wname = "W_" + obj.objective_id
    formulas.append({"name": wname, "unit": "1", "expr": _max_chain(parts), "origin": "user_explicit"})
    form.update(parameters=big, formulas=formulas, conditions=[{"lhs": wname, "op": ">=", "rhs": "0"}])
    form["source_quote"] = f"For every {box_text}, {wname} >= 0"
    return form
