"""Which premises of an infeasibility proof the user did not state (Layer 3, deterministic, zero LLM).

A 0x17 proof is exact mathematics over whatever was asserted. It is a statement about the user's problem only when every
assertion it rests on was stated by the user, or comes from the sealed SHBT pack. This module walks a certificate's
minimal unsatisfiable subset and names the rest: AI-assumed ranges, limits, constants and locked laws, and component
laws that are not the locked specification at all (a model the reasoning tier wrote during the search).

`record` is the lock-time provenance record (service.assumptions). Without one the sealed TaskSpec was supplied as a
structured specification, so its own items count as stated; a component law outside it is still nobody's statement.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping

from hypo_verify.ir.expr_ast import const_from_number, expr_free_symbols, render_expr, substitute_expr

from ..composition.rhs_expr import RhsError, parse_rhs
from ..composition.system_ir import expr_of
from ..schemas.system_ir import CONSTRAINT, OBJECTIVE, SystemModelIR
from ..schemas.task_spec import TaskSpec
from ..sim.differential import SplitMix64
from .gate_l2_domain import _NotBoundable, output_expression, reachable_interval

__all__ = ["PremiseAnalysis", "analyse_premises", "locked_law_texts", "law_matches_lock"]

_SAMPLES = 8
_REL_TOL = 1e-9
_SEED = 0x17


@dataclass(frozen=True)
class PremiseAnalysis:
    assumed: tuple[str, ...] = ()       # readable premises the user did not state
    invented: tuple[str, ...] = ()      # component ids whose law is not sealed in the lock (replaceable by another model)


def locked_law_texts(task: TaskSpec) -> dict[str, str]:
    """symbol -> right-hand side of every explicit law the lock carries (bare-symbol equalities and definitions)."""
    out: dict[str, str] = {}
    for eq in getattr(task, "governing_equations", ()) or ():
        lhs = (eq.lhs_expr or "").strip()
        if lhs.isidentifier():
            out.setdefault(lhs, eq.rhs_expr)
    for spec in (*task.objectives, *task.constraints):
        if getattr(spec, "definition_expr", None):
            out.setdefault(str(spec.metric_port).rsplit(".", 1)[-1], spec.definition_expr)
    return out


def _lock_closed(task: TaskSpec, symbol: str, laws: Mapping[str, str], stack: tuple[str, ...] = ()) -> Any | None:
    """The locked law of `symbol` with constants and upstream locked laws substituted, as an expression node."""
    if symbol in stack or len(stack) > 32:
        return None
    try:
        node = parse_rhs(laws[symbol])
    except (RhsError, KeyError):
        return None
    env: dict[str, Any] = {}
    dvs = {d.name for d in task.design_variables}
    for name in sorted(expr_free_symbols(node)):
        if name in dvs:
            continue
        if name in task.global_constants:
            env[name] = const_from_number(float(task.global_constants[name][0]))
        elif name in laws:
            sub = _lock_closed(task, name, laws, (*stack, symbol))
            if sub is not None:
                env[name] = sub
    return substitute_expr(node, env)


def _with_constants(task: TaskSpec, node: Any) -> Any:
    env = {n: const_from_number(float(task.global_constants[n][0]))
           for n in expr_free_symbols(node) if n in task.global_constants}
    return substitute_expr(node, env)


def _component_exprs(ir: SystemModelIR, task: TaskSpec, component: Any, equation: Mapping[str, Any]) -> list[Any]:
    """The component's law as emitted (pinned parameters and locked constants substituted) and as composed over the
    design variables, when the wiring closes it."""
    pinned: dict[str, Any] = {}
    for port in component.ports:
        if port.role.value == "READ_ONLY_PARAMETER":
            value = component.constants.get(port.name, (port.default_value,))[0]
            if value is not None:
                pinned[port.name] = const_from_number(float(value))
    out = [_with_constants(task, substitute_expr(expr_of(equation["expr"]), pinned))]
    closed = output_expression(ir, component.component_id, str(equation["target"]))
    if closed is not None:
        out.append(_with_constants(task, expr_of(closed)))
    return out


def _same_function(a: Any, b: Any, task: TaskSpec) -> bool:
    """Exact-enough functional equality of two expression nodes: equal at every sample point of the design box."""
    names = sorted(set(expr_free_symbols(a)) | set(expr_free_symbols(b)))
    box = {d.name: (float(d.lo), float(d.hi)) for d in task.design_variables}
    rng = SplitMix64(_SEED)
    left, right = a.model_dump(mode="json"), b.model_dump(mode="json")
    compared = 0
    for _ in range(_SAMPLES):
        point = {}
        for name in names:
            lo, hi = box.get(name, (0.5, 2.0))
            value = lo + rng.next_f64() * (hi - lo)
            point[name] = (value, value)
        values = []
        for node in (left, right):
            try:
                lo, hi = reachable_interval(node, point)
            except (_NotBoundable, ValueError, KeyError, ZeroDivisionError, OverflowError):
                return False
            values.append(0.5 * (lo + hi))
        if not all(math.isfinite(v) for v in values):
            continue
        if not math.isclose(values[0], values[1], rel_tol=_REL_TOL, abs_tol=1e-300):
            return False
        compared += 1
    return compared >= _SAMPLES // 2


def law_matches_lock(ir: SystemModelIR, task: TaskSpec, component: Any, port: str) -> str | None:
    """The locked symbol whose law this component output encodes, or None when the component is a different model."""
    laws = locked_law_texts(task)
    equation = next((e for e in component.equations if e.get("kind") == "assign" and e.get("target") == port), None)
    if equation is None:
        return None
    candidates = [port]
    for wire in ir.wires:
        if wire.src_component != component.component_id or wire.src_port != port:
            continue
        if wire.dst_component in (OBJECTIVE, CONSTRAINT):
            for spec in (*task.objectives, *task.constraints):
                key = getattr(spec, "constraint_id", None) or getattr(spec, "objective_id", None)
                if key == wire.dst_port:
                    candidates.append(str(spec.metric_port).rsplit(".", 1)[-1])
        else:
            candidates.append(wire.dst_port)
    mine = _component_exprs(ir, task, component, equation)
    for symbol in dict.fromkeys(candidates):
        if symbol not in laws:
            continue
        theirs = [_with_constants(task, parse_rhs(laws[symbol]))]
        closed = _lock_closed(task, symbol, laws)
        if closed is not None:
            theirs.append(closed)
        if any(_same_function(a, b, task) for a in mine for b in theirs):
            return symbol
    return None


def _unit(unit: str) -> str:
    return "" if unit in ("", "1") else f" {unit}"


def analyse_premises(cert: Any, ir: SystemModelIR | None, task: TaskSpec, record: Mapping[str, Any] | None = None,
                     *, pack_components: frozenset[str] = frozenset()) -> PremiseAnalysis:
    record = record or {}
    items = {kind: {str(x.get(key)): x for x in record.get(kind, ()) or ()}
             for kind, key in (("constants", "name"), ("bounds", "name"), ("constraints", "id"), ("laws", "symbol"))}
    laws = locked_law_texts(task)
    constraints = {k.constraint_id: k for k in task.constraints}
    assumed: list[str] = []
    invented: list[str] = []
    seen: set[str] = set()

    def note(text: str) -> None:
        if text not in assumed:
            assumed.append(text)

    def constant(name: str) -> None:
        item = items["constants"].get(name)
        if item and item.get("source") == "assumed":
            note(f"constant {name} = {float(item['value']):g}{_unit(str(item.get('unit', '')))}")

    def bounds(name: str) -> None:
        item = items["bounds"].get(name)
        if item and "assumed" in (item.get("lo_source"), item.get("hi_source")):
            note(f"range {name} in [{float(item['lo']):g}, {float(item['hi']):g}]{_unit(str(item.get('unit', '')))}")

    def locked(symbol: str, inputs: frozenset[str] = frozenset()) -> None:
        """A locked law entered the proof: it and everything inlined into it must be the user's."""
        if symbol in seen:
            return
        seen.add(symbol)
        item = items["laws"].get(symbol)
        if item and item.get("source") == "assumed":
            note(f"law {symbol} = {laws.get(symbol, '?')}")
        for name in expr_free_symbols(parse_rhs(laws[symbol])) if symbol in laws else ():
            if name in task.global_constants:
                constant(name)
            elif name in laws and name not in inputs:
                locked(name, inputs)

    def invent(component: Any, port: str | None) -> None:
        cid = component.component_id
        if cid not in invented:
            invented.append(cid)
        for eq in component.equations:
            if eq.get("kind") == "assign" and (port is None or eq.get("target") == port):
                note(f"law {cid}: {eq['target']} = {render_expr(expr_of(eq['expr']))}")

    def component_law(cid: str, port: str | None) -> None:
        component = ir.get_component(cid) if ir is not None else None
        if component is None:
            return
        for eq in component.equations:
            if eq.get("kind") != "assign" or (port is not None and eq.get("target") != port):
                continue
            used = expr_free_symbols(expr_of(eq["expr"]))
            for name in used:
                if name in task.global_constants:
                    constant(name)
            for name in component.constants:
                if name in used:
                    constant(name)
            if cid in pack_components:
                continue  # sealed pack law: disclosed by the CONDITIONAL_SHBT_MODEL banner
            symbol = law_matches_lock(ir, task, component, str(eq["target"]))
            if symbol is None:
                invent(component, str(eq["target"]))
            else:
                inputs = frozenset(p.name for p in component.ports if p.role.value == "INPUT_PORT")
                locked(symbol, inputs)

    def closure_of(cid: str, stack: set[str]) -> None:
        """Interval proofs compose the whole upstream chain, so every component and design range on it is a premise."""
        if ir is None or cid in stack:
            return
        stack.add(cid)
        component_law(cid, None)
        for wire in ir.wires:
            if wire.dst_component == cid:
                if wire.src_component == "$DESIGN_VAR":
                    bounds(wire.src_port)
                elif wire.src_component == "$GLOBAL_CONST":
                    constant(wire.src_port)
                else:
                    closure_of(wire.src_component, stack)

    interval = getattr(cert, "method", "") != "Z3_QF_NRA_MUS"
    if interval:
        for d in task.design_variables:
            bounds(d.name)
    for label in getattr(cert, "mus", ()) or ():
        kind, _, name = str(label).partition(":")
        if kind == "box":
            bounds(name)
        elif kind == "constraint":
            item = items["constraints"].get(name)
            spec = constraints.get(name)
            if item and item.get("source") == "assumed":
                note(f"limit {item['metric']} {item['cmp']} {item['rhs']}{_unit(str(item.get('unit', '')))}")
            if spec is not None:    # a limit on a locked constant rests on its value
                constant(str(spec.metric_port).rsplit(".", 1)[-1])
            if spec is not None and spec.rhs_expr:
                for symbol in expr_free_symbols(parse_rhs(spec.rhs_expr)):
                    constant(symbol)
            if interval and ir is not None and spec is not None:
                sources = [w for w in ir.wires if w.dst_component == CONSTRAINT and w.dst_port == name]
                if sources:
                    closure_of(sources[0].src_component, set())
        elif kind == "definition":
            if name in laws:
                locked(name)
        elif kind == "law":
            cid, _, port = name.partition(".")
            component_law(cid, port or None)
        elif kind == "law_domain":
            cid = name.partition(".")[0]
            component = ir.get_component(cid) if ir is not None else None
            if component is not None and cid not in pack_components:
                outputs = [e["target"] for e in component.equations if e.get("kind") == "assign"]
                if not any(law_matches_lock(ir, task, component, str(port)) for port in outputs):
                    invent(component, None)
    return PremiseAnalysis(tuple(assumed[:24]), tuple(invented))
