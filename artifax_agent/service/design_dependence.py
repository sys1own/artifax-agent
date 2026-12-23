"""Which design variables each quantity of a drafted or locked task depends on (Layer 5, deterministic, zero LLM).

A hard constraint whose metric is computed from no design variable can never separate one design from another: it is true
for every design or false for every design, so a limit "applied" to it is not enforced at all. The dependence follows
definitions, governing equations and the unknowns that implicit relations solve for. A quantity no law defines (a component
will produce it later) is unknown, never "independent": only a provable empty dependence is reported.
"""
from __future__ import annotations

from typing import Any, Iterable

from hypo_verify.ir.function_registry import BUILTIN_CONSTANTS

from ..control.direct_definition import grounded_choice
from .expression_preflight import orchestration_rhs_symbols

__all__ = ["DependencyMap", "dependency_map", "independent_constraints", "describe_constraint"]


def _symbols(expr: Any) -> frozenset[str] | None:
    try:
        return frozenset(orchestration_rhs_symbols(str(expr)))
    except (ValueError, TypeError, KeyError):
        return None


def _short(port: Any) -> str:
    return str(port).rsplit(".", 1)[-1]


def _constant_names(spec: Any) -> set[str]:
    found = getattr(spec, "constants", None)
    if found is None:
        found = getattr(spec, "global_constants", ()) or ()
    if isinstance(found, dict):
        return set(found)
    return {c.name for c in found}


class DependencyMap:
    """Symbol -> the design variables it is computed from."""

    def __init__(self, variables: set[str], fixed: set[str], resolved: dict[str, frozenset[str]],
                 unresolved: set[str], implicit: frozenset[str] = frozenset()) -> None:
        self.implicit = implicit                    # unknowns that implicit relations solve for
        self._variables = variables
        self._fixed = fixed
        self._resolved = resolved
        self._unresolved = unresolved

    def of(self, symbols: Iterable[str]) -> frozenset[str] | None:
        """Design variables behind `symbols`; None when none is known but some symbol has no law at all."""
        found: set[str] = set()
        unknown = False
        for name in symbols:
            if name in self._variables:
                found.add(name)
            elif name in self._fixed:
                continue
            elif name in self._resolved:
                found |= self._resolved[name]
                unknown = unknown or name in self._unresolved
            else:
                unknown = True
        if found:
            return frozenset(found)
        return None if unknown else frozenset()


def dependency_map(spec: Any) -> DependencyMap:
    """Build the dependence of every defined or solved symbol of a planner directive, TaskSpecDraft or TaskSpec."""
    variables = {d.name for d in spec.design_variables}
    fixed = (_constant_names(spec) | set(BUILTIN_CONSTANTS)) - variables
    options: dict[str, list[frozenset[str]]] = {}
    relations: list[frozenset[str]] = []
    for eq in getattr(spec, "governing_equations", ()) or ():
        lhs = str(eq.lhs_expr).strip()
        left, right = _symbols(lhs), _symbols(eq.rhs_expr)
        if left is None or right is None:
            continue
        if lhs.isidentifier() and lhs not in variables and lhs not in fixed:
            options.setdefault(lhs, []).append(right)
        else:
            relations.append(left | right)
    for item in (*spec.objectives, *spec.constraints):
        expr = getattr(item, "definition_expr", None)
        metric = _short(item.metric_port)
        if not expr or metric in variables or metric in fixed:
            continue
        symbols = _symbols(expr)
        if symbols is not None:
            options.setdefault(metric, []).append(symbols)

    # a symbol with several equations is defined by the one that is computable without a cycle; the others are relations.
    # A symbol only reachable through a cycle is solved by all of its equations together, so it depends on all of them.
    chosen = grounded_choice(options, variables | fixed)
    definitions: dict[str, frozenset[str]] = {}
    for name, candidates in options.items():
        if name in chosen:
            definitions[name] = candidates[chosen[name]]
            relations.extend(c | {name} for i, c in enumerate(candidates) if i != chosen[name])
        else:
            definitions[name] = frozenset().union(*candidates)

    def closure(start: Iterable[str]) -> set[str]:
        seen: set[str] = set()
        todo = list(start)
        while todo:
            name = todo.pop()
            if name in seen:
                continue
            seen.add(name)
            todo.extend(definitions.get(name, ()))
        return seen

    # implicit relations: group the ones that share an unknown; a group with no more unknowns than relations solves them
    groups: list[tuple[set[str], set[str], int]] = []        # (unknowns, closure, number of relations)
    for relation in relations:
        reach = closure(relation)
        unknowns = {s for s in reach if s not in variables and s not in fixed and s not in definitions}
        if not unknowns:
            continue
        count = 1
        kept = []
        for other_unknowns, other_reach, other_count in groups:
            if other_unknowns & unknowns:
                unknowns |= other_unknowns
                reach |= other_reach
                count += other_count
            else:
                kept.append((other_unknowns, other_reach, other_count))
        groups = [*kept, (unknowns, reach, count)]
    solved: dict[str, frozenset[str]] = {}
    for unknowns, reach, count in groups:
        if len(unknowns) <= count:
            for name in unknowns:
                solved[name] = frozenset(reach & variables)

    resolved: dict[str, frozenset[str]] = {**solved, **{name: frozenset() for name in definitions}}
    unresolved: set[str] = set()
    changed = True
    while changed:
        changed = False
        for name, symbols in definitions.items():
            found: set[str] = set(resolved[name])
            unknown = name in unresolved
            for s in symbols:
                if s in variables:
                    found.add(s)
                elif s in fixed:
                    continue
                elif s in resolved:
                    found |= resolved[s]
                    unknown = unknown or s in unresolved
                else:
                    unknown = True
            if found != resolved[name] or (unknown and name not in unresolved):
                resolved[name] = frozenset(found)
                if unknown:
                    unresolved.add(name)
                changed = True
    return DependencyMap(variables, fixed, resolved, unresolved, frozenset(solved))


def describe_constraint(con: Any) -> str:
    rhs = con.rhs_expr if getattr(con, "rhs_expr", None) else f"{con.threshold:g}"
    unit = str(getattr(con, "unit_expr", "") or "").strip()
    return f"{con.constraint_id} ({_short(con.metric_port)} {con.comparator} {rhs}{'' if unit in ('', '1') else ' ' + unit})"


def independent_constraints(spec: Any) -> list[Any]:
    """Hard constraints provably computed from no design variable."""
    deps = dependency_map(spec)
    found = []
    for con in spec.constraints:
        symbols = {_short(con.metric_port)}
        if getattr(con, "rhs_expr", None):
            rhs = _symbols(con.rhs_expr)
            if rhs is None:
                continue
            symbols |= rhs
        if deps.of(symbols) == frozenset():
            found.append(con)
    return found
