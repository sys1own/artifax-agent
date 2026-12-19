"""Zero-LLM target-attainability claim (Layer 4): the sibling of `bound_claim.build_bound_form`.

For an objective J with a locked target T and hard constraints with violations u_i(x) = -slack_i(x) (u_i <= 0 iff constraint i holds):

    W(x) = max( (T - J(x)) / s_J , u_1(x) / s_1 , ... , u_n(x) / s_n )      MAXIMIZE   (J(x) - T for MINIMIZE)
    claim (forall_domain over the locked design box):   W(x) > 0

`W(x) > 0` for every x means: whenever every hard constraint holds, the target is missed, i.e. the target is unattainable under the
certified laws. `T - J` and each `u_i` generally carry different SI dimensions, so every argument is divided by a strictly positive
scale (|T|, |threshold_i|, or 1) before the `max`: the claim is sign-based, so a positive scale never changes its truth value
(`max(a/s_a, b/s_b) > 0` iff `a > 0 or b > 0`), and the composed expressions already inline every constant as a bare SI number, the
same unit-safe pattern `bound_claim.py` uses. The whole claim is then dimensionless and cannot trip E_DIMENSIONAL_MISMATCH.

Soundness gates (all zero-token, checked before any cycle is spent): J is closed in the SystemModelIR, every component has fidelity
>= 2, the certified coverage is complete, every constraint has an algebraic closure, and every READ_ONLY parameter the claim
references is bound to a locked `TaskSpec.global_constants` entry (externalised big literals `kc*` are numeric constants).
"""
from __future__ import annotations

from typing import Any, Mapping

from hypo_verify.ir.expr_ast import render_expr

from ..composition.system_ir import expr_of
from ..consistency.gate_l2_domain import output_expression
from ..consistency.infeasibility import constraint_slack_expression
from ..schemas.system_ir import OBJECTIVE, SystemModelIR
from ..schemas.task_spec import ObjectiveSpec, TaskSpec
from .bound_claim import _externalise_big_constants, _max_chain, _neg

__all__ = ["build_objective_only_form", "build_attainability_form", "explain_attainability"]


def _scale(v: float | None) -> str:
    """A strictly positive, finite scale as a decimal literal (|v| when v is a usable number, else 1)."""
    try:
        f = abs(float(v))
    except (TypeError, ValueError):
        return "1"
    return repr(f) if f > 1e-300 and f < 1e300 else "1"


def explain_attainability(task: TaskSpec, ir: SystemModelIR | None, obj: ObjectiveSpec, *,
                          coverage_ok: bool = True) -> tuple[dict[str, Any] | None, str]:
    """(form, reason). `form` is None with a machine-readable `reason` when a soundness gate refuses to compose the claim."""
    if ir is None:
        return None, "NO_CLOSED_MODEL"
    if obj.target_value is None:
        return None, "NO_LOCKED_TARGET"
    if not all(int(c.fidelity_tier) >= 2 for c in ir.components):
        return None, "FIDELITY_BELOW_2"
    if not coverage_ok:
        return None, "COVERAGE_INCOMPLETE"
    src = next((w for w in ir.wires if w.dst_component == OBJECTIVE and w.dst_port == obj.objective_id), None)
    jexpr = output_expression(ir, src.src_component, src.src_port) if src else None
    if jexpr is None:
        return None, "OBJECTIVE_NOT_CLOSED"
    big: list[dict[str, Any]] = []
    seen: dict[tuple[str, str], str] = {}
    jexpr = _externalise_big_constants(jexpr, big, seen)
    maximize = obj.direction == "MAXIMIZE"
    target = float(obj.target_value)
    sj = _scale(target)
    searched = [{"name": d.name, "unit": "1", "low": repr(d.lo), "high": repr(d.hi)} for d in ir.design_variables]
    box_text = ", ".join(f"{d.name} in [{d.lo!r}, {d.hi!r}]" for d in ir.design_variables)
    jname, gname, wname = "J_" + obj.objective_id, "g_" + obj.objective_id, "W_" + obj.objective_id
    gsrc = f"(({target!r} - {jname}) / {sj})" if maximize else f"(({jname} - {target!r}) / {sj})"
    formulas: list[dict[str, Any]] = [
        {"name": jname, "unit": "1", "expr": render_expr(expr_of(jexpr))},
        {"name": gname, "unit": "1", "expr": gsrc, "origin": "user_explicit"}]
    parts = [gname]
    for k in task.constraints:
        got = constraint_slack_expression(ir, task, k)
        if got is None:
            return None, "CONSTRAINT_NOT_COMPOSABLE"
        slack, _strict = got
        slack = _externalise_big_constants(slack, big, seen)
        v = f"v_{k.constraint_id}"
        s = _scale(getattr(k, "threshold", None))
        formulas.append({"name": v, "unit": "1", "expr": f"({render_expr(expr_of(_neg(slack)))}) / {s}", "origin": "user_explicit"})
        parts.append(v)
    # max() is binary: fold right-to-left through named intermediates (a 3-way Max is flattened by the verifier's symbolic
    # check and then refused; the caller falls back to the stronger objective-only claim)
    acc = parts[-1]
    for i, part in enumerate(reversed(parts[:-1])):
        last = i == len(parts) - 2
        name = wname if last else f"M{i}_{obj.objective_id}"
        expr = f"max({part}, {acc})"
        formulas.append({"name": name, "unit": "1", "expr": expr, "origin": "user_explicit"})
        acc = name
    if len(parts) == 1:
        formulas.append({"name": wname, "unit": "1", "expr": gname, "origin": "user_explicit"})
    # every READ_ONLY parameter the claim references must be a locked constant (or an externalised numeric literal)
    locked = set(task.global_constants)
    unbound = [p["name"] for p in big if not (str(p["name"]).startswith("kc") or p["name"] in locked)]
    if unbound:
        return None, "UNBOUND_READ_ONLY_PARAMETER:" + ",".join(unbound)
    form = {
        "schema_version": "invar.form.sweep.v1", "scientific_domain": "PHYSICS_THERMO",
        "problem_summary": f"certified unattainability of the target of {obj.objective_id} over the feasible designs",
        "quantifier": "forall_domain", "parameters": big, "searched": searched, "formulas": formulas, "extrema": [],
        "claim_unit": "1", "conditions": [{"lhs": wname, "op": ">", "rhs": "0"}],
        "source_quote": f"For every {box_text}, {wname} > 0"}
    return form, "OK"


def build_attainability_form(task: TaskSpec, ir: SystemModelIR | None, obj: ObjectiveSpec, *,
                             coverage_ok: bool = True) -> dict[str, Any] | None:
    return explain_attainability(task, ir, obj, coverage_ok=coverage_ok)[0]


def build_objective_only_form(task: TaskSpec, ir: SystemModelIR | None, obj: ObjectiveSpec, *,
                              coverage_ok: bool = True) -> dict[str, Any] | None:
    """Fallback claim when `W = max(...)` is dominated by the objective gap everywhere (the verifier then cannot identify the
    constraint inputs): `(T - J(x)) / s_J > 0` for every x in the declared box, over the design variables J actually depends on.
    It is strictly STRONGER than `W > 0` (it ignores the hard constraints), so a verified claim still proves the target
    unattainable; a falsified one proves nothing about the constrained problem and is recorded as friction by the caller."""
    import re

    if ir is None or obj.target_value is None or not coverage_ok or not all(int(c.fidelity_tier) >= 2 for c in ir.components):
        return None
    src = next((w for w in ir.wires if w.dst_component == OBJECTIVE and w.dst_port == obj.objective_id), None)
    jexpr = output_expression(ir, src.src_component, src.src_port) if src else None
    if jexpr is None:
        return None
    big: list[dict[str, Any]] = []
    jexpr = _externalise_big_constants(jexpr, big, {})
    text = render_expr(expr_of(jexpr))
    used = [d for d in ir.design_variables if re.search(rf"(?<![A-Za-z0-9_]){re.escape(d.name)}(?![A-Za-z0-9_])", text)]
    if not used or [p for p in big if not (str(p["name"]).startswith("kc") or p["name"] in set(task.global_constants))]:
        return None
    target = float(obj.target_value)
    jname, gname = "J_" + obj.objective_id, "g_" + obj.objective_id
    gsrc = f"(({target!r} - {jname}) / {_scale(target)})" if obj.direction == "MAXIMIZE" else f"(({jname} - {target!r}) / {_scale(target)})"
    box_text = ", ".join(f"{d.name} in [{d.lo!r}, {d.hi!r}]" for d in used)
    return {
        "schema_version": "invar.form.sweep.v1", "scientific_domain": "PHYSICS_THERMO",
        "problem_summary": f"certified unattainability of the target of {obj.objective_id} over the design box",
        "quantifier": "forall_domain", "parameters": big,
        "searched": [{"name": d.name, "unit": "1", "low": repr(d.lo), "high": repr(d.hi)} for d in used],
        "formulas": [{"name": jname, "unit": "1", "expr": text}, {"name": gname, "unit": "1", "expr": gsrc, "origin": "user_explicit"}],
        "extrema": [], "claim_unit": "1", "conditions": [{"lhs": gname, "op": ">", "rhs": "0"}],
        "source_quote": f"For every {box_text}, {gname} > 0"}
