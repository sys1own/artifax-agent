"""Structured revision deltas for Linked Revisions (Layer 5, deterministic, zero LLM).

A revision child must lock the SAME engineering problem as its parent plus exactly the requested change. v1 re-translated
the whole problem from prose and silently drifted (heat load 400 W -> 100 W, inlet 310 K -> 293 K, different variables).
Here the parent's sealed TaskSpec is converted losslessly to a `TaskSpecDraft`, the LLM emits only a `TaskSpecDelta`, and
`apply_delta` merges it deterministically, so every unmentioned constant, variable, objective and constraint survives
byte for byte. `changes_vs_parent` is the deterministic diff recorded next to the child.
"""
from __future__ import annotations

import math
import re
from typing import Any

from .lock import derived_constant_names
from ..schemas.errors import ConfigError
from ..schemas.llm_io import (
    ConstantDraft, ConstraintDraft, DesignVariableDraft, GoverningEquationDraft, ObjectiveDraft, TaskSpecDelta,
    TaskSpecDraft,
)
from ..schemas.task_spec import TaskSpec

__all__ = ["task_to_draft", "apply_delta", "changes_vs_parent", "keep_parent_wording", "same_unit"]


def task_to_draft(task: TaskSpec) -> TaskSpecDraft:
    """Lossless inverse of the deterministic lock for every field the draft carries."""
    derived = derived_constant_names(task)     # recomputed by the next lock, so a revised input cannot leave them stale
    return TaskSpecDraft(
        task_id=task.task_id, physical_regime=task.physical_regime, required_subsystems=tuple(task.required_subsystems),
        design_variables=tuple(DesignVariableDraft(name=d.name, unit_expr=d.unit_expr, lo=d.lo, hi=d.hi)
                               for d in task.design_variables),
        objectives=tuple(ObjectiveDraft(objective_id=o.objective_id, metric_port=o.metric_port, direction=o.direction,
                                        unit_expr=o.unit_expr, hypervolume_ref=o.hypervolume_ref,
                                        target_value=o.target_value, definition_expr=o.definition_expr)
                         for o in task.objectives),
        constraints=tuple(ConstraintDraft(constraint_id=k.constraint_id, description=k.description,
                                          metric_port=k.metric_port, comparator=k.comparator, threshold=k.threshold,
                                          unit_expr=k.unit_expr, rhs_expr=k.rhs_expr,
                                          definition_expr=k.definition_expr) for k in task.constraints),
        global_constants=tuple(ConstantDraft(name=n, value=v[0], unit_expr=v[1])
                               for n, v in task.global_constants.items() if n not in derived),
        governing_equations=tuple(GoverningEquationDraft(
            equation_id=eq.equation_id, description=eq.description, lhs_expr=eq.lhs_expr, rhs_expr=eq.rhs_expr,
            unit_expr=eq.unit_expr, rel_tolerance=eq.rel_tolerance) for eq in task.governing_equations))


def _merge(old: tuple[Any, ...], key: str, removes: tuple[str, ...], sets: tuple[Any, ...], kind: str) -> tuple[Any, ...]:
    ids = {getattr(x, key) for x in old}
    unknown = [r for r in removes if r not in ids]
    if unknown:
        raise ConfigError("REVISION_DELTA_UNKNOWN_ID", f"cannot remove {kind} {unknown}: not in the parent specification "
                                                        f"(parent has {sorted(ids)})")
    new = {getattr(x, key): x for x in sets}
    out = [new.pop(getattr(x, key), x) for x in old if getattr(x, key) not in removes]
    out.extend(v for k, v in new.items() if k not in removes)
    return tuple(out)


def _inherit_identity(old: tuple[Any, ...], key: str, sets: tuple[Any, ...], directive: str | None) -> tuple[Any, ...]:
    """A `set_*` entry that re-states an existing id keeps that entry's identity unless the directive says otherwise.

    The model tends to emit a whole replacement entry for a one-field change (for example a new threshold). Two identity
    fields are easy to lose that way: `definition_expr` (omitted -> the locked formula silently disappears) and
    `metric_port` (rewritten to a different port -> the child optimizes another quantity). An omitted `definition_expr` is
    inherited from the parent entry with the same id while the metric port is unchanged; a metric port that differs from
    the parent's reverts to the parent's unless the directive text names the new port explicitly."""
    by_id = {getattr(x, key): x for x in old}
    text = directive or ""
    out = []
    for new in sets:
        prev = by_id.get(getattr(new, key))
        if prev is None or not hasattr(new, "metric_port"):
            out.append(new)
            continue
        upd: dict[str, Any] = {}
        if new.metric_port != prev.metric_port and (directive is None or new.metric_port not in text):
            upd["metric_port"] = prev.metric_port
        port = upd.get("metric_port", new.metric_port)
        if getattr(new, "definition_expr", None) is None and port == prev.metric_port and \
                getattr(prev, "definition_expr", None) is not None:
            upd["definition_expr"] = prev.definition_expr
        out.append(new.model_copy(update=upd) if upd else new)
    return tuple(out)


def apply_delta(parent: TaskSpecDraft, delta: TaskSpecDelta, directive: str | None = None) -> TaskSpecDraft:
    """Parent draft + delta -> child draft. Pure; unmentioned entries are the parent's own objects, unchanged.

    `directive` (the user's revision text) lets a re-stated entry keep its parent identity (`_inherit_identity`)."""
    subsystems = tuple(dict.fromkeys(list(parent.required_subsystems) + list(delta.add_required_subsystems)))
    return TaskSpecDraft(
        task_id=parent.task_id,
        physical_regime=delta.physical_regime if delta.physical_regime else parent.physical_regime,
        required_subsystems=subsystems,
        design_variables=_merge(parent.design_variables, "name", delta.remove_design_variables,
                                delta.set_design_variables, "design variable"),
        objectives=_merge(parent.objectives, "objective_id", delta.remove_objectives,
                          _inherit_identity(parent.objectives, "objective_id", delta.set_objectives, directive),
                          "objective"),
        constraints=_merge(parent.constraints, "constraint_id", delta.remove_constraints,
                           _inherit_identity(parent.constraints, "constraint_id", delta.set_constraints, directive),
                           "constraint"),
        global_constants=_merge(parent.global_constants, "name", delta.remove_constants, delta.set_constants,
                                "constant"),
        governing_equations=_merge(parent.governing_equations, "equation_id", delta.remove_governing_equations,
                                   delta.set_governing_equations, "governing equation"))


def same_unit(a: str, b: str) -> bool:
    """Two spellings of one unit (`rad/s` and `1/s`)."""
    from hypo_verify.ir.units import UnitError, parse_unit

    try:
        x, y = parse_unit(a), parse_unit(b)
    except (UnitError, ValueError, TypeError):
        return False
    return (tuple(x.dim), x.scale, x.offset) == (tuple(y.dim), y.scale, y.offset)


def _same_expression(a: str, b: str) -> bool:
    from .expression_preflight import canonical_orchestration_rhs_key

    try:
        return canonical_orchestration_rhs_key(a) == canonical_orchestration_rhs_key(b)
    except ValueError:
        return False


_LIMIT_NAME_RE = re.compile(r"(?i)(?:^|_)(?:max|min|limit|cap|allow\w*)(?:_|$)")


def _derived_regime(draft: TaskSpecDraft) -> str:
    """A regime line written only from the sealed items, so it can never contradict them."""
    def limit(k: Any) -> str:
        right = k.rhs_expr if k.rhs_expr else f"{k.threshold:g}"
        return f"{k.metric_port} {k.comparator} {right}" + ("" if k.unit_expr in ("", "1") else f" {k.unit_expr}")

    return "; ".join(filter(None, (
        ", ".join(draft.required_subsystems),
        "objectives: " + ", ".join(f"{o.direction.lower()} {o.metric_port}" for o in draft.objectives),
        "limits: " + ", ".join(limit(k) for k in draft.constraints) if draft.constraints else "",
        "design ranges: " + ", ".join(
            f"{d.name} in [{d.lo:g}, {d.hi:g}]" + ("" if d.unit_expr in ("", "1") else f" {d.unit_expr}")
            for d in draft.design_variables))))[:1200]


def refresh_revision(parent: TaskSpecDraft, child: TaskSpecDraft) -> TaskSpecDraft:
    """A revision that changed a sealed item must not keep the parent's description of it: a constant that only mirrored a
    limit the revision moved is dropped (or moved with it), and the regime text is rebuilt from the child's own items."""
    body = {"description", "physical_regime", "required_subsystems", "task_id"}

    def items(draft: TaskSpecDraft) -> list[Any]:
        return [[x.model_dump(exclude=body) for x in group] for group in
                (draft.design_variables, draft.objectives, draft.constraints, draft.global_constants,
                 draft.governing_equations)]

    if items(parent) == items(child):
        return child
    used = {name for draft_items in (child.objectives, child.constraints) for x in draft_items
            for text in (x.definition_expr, getattr(x, "rhs_expr", None)) if text
            for name in re.findall(r"[A-Za-z_]\w*", text)}
    used |= {name for e in child.governing_equations for name in re.findall(r"[A-Za-z_]\w*", f"{e.lhs_expr} {e.rhs_expr}")}
    limits = {k.constraint_id: k for k in child.constraints}
    moved = [(k, limits[k.constraint_id]) for k in parent.constraints
             if k.threshold is not None and k.constraint_id in limits and limits[k.constraint_id].threshold is not None
             and limits[k.constraint_id].threshold != k.threshold]
    constants = []
    for c in child.global_constants:
        new = next((now.threshold for old, now in moved
                    if math.isclose(c.value, old.threshold, rel_tol=1e-9) and same_unit(c.unit_expr, old.unit_expr)), None)
        if new is None:
            constants.append(c)
        elif c.name in used:
            constants.append(c.model_copy(update={"value": new}) if _LIMIT_NAME_RE.search(c.name) else c)

    return child.model_copy(update={"global_constants": tuple(constants), "physical_regime": _derived_regime(child)})


def keep_parent_wording(parent: TaskSpecDraft, child: TaskSpecDraft) -> TaskSpecDraft:
    """An entry the revision only reworded (description, unit or formula spelling) is the parent's own entry, so the
    diff lists real changes only."""
    def keep(items: tuple[Any, ...], source: tuple[Any, ...], key: str) -> tuple[Any, ...]:
        old = {getattr(p, key): p for p in source}
        out = []
        for item in items:
            prior = old.get(getattr(item, key))
            if prior is not None:
                unit = getattr(item, "unit_expr", None)
                if unit is not None and unit != prior.unit_expr and same_unit(unit, prior.unit_expr):
                    item = item.model_copy(update={"unit_expr": prior.unit_expr})
                for name in ("rhs_expr", "definition_expr"):
                    old_text, new_text = getattr(prior, name, None), getattr(item, name, None)
                    if old_text and new_text and old_text != new_text and _same_expression(old_text, new_text):
                        item = item.model_copy(update={name: old_text})
                if prior.model_dump(exclude={"description"}) == item.model_dump(exclude={"description"}):
                    item = prior
            out.append(item)
        return type(items)(out)

    constants = "global_constants" if hasattr(child, "global_constants") else "constants"
    return child.model_copy(update={
        constants: keep(getattr(child, constants), parent.global_constants, "name"),
        "design_variables": keep(child.design_variables, parent.design_variables, "name"),
        "objectives": keep(child.objectives, parent.objectives, "objective_id"),
        "constraints": keep(child.constraints, parent.constraints, "constraint_id"),
        "governing_equations": keep(child.governing_equations, parent.governing_equations, "equation_id"),
    })


def _index(items: tuple[Any, ...], key: str) -> dict[str, dict[str, Any]]:
    return {getattr(x, key): x.model_dump(mode="json") for x in items}


def changes_vs_parent(parent: TaskSpecDraft, child: TaskSpecDraft) -> list[dict[str, Any]]:
    """Deterministic parent->child diff: one record per added / removed / modified entry (order-stable)."""
    out: list[dict[str, Any]] = []
    for kind, key, a, b in (("constant", "name", parent.global_constants, child.global_constants),
                            ("design_variable", "name", parent.design_variables, child.design_variables),
                            ("objective", "objective_id", parent.objectives, child.objectives),
                            ("constraint", "constraint_id", parent.constraints, child.constraints),
                            ("governing_equation", "equation_id", parent.governing_equations, child.governing_equations)):
        ia, ib = _index(a, key), _index(b, key)
        for k in sorted(ia.keys() - ib.keys()):
            out.append({"change": "removed", "kind": kind, "id": k, "before": ia[k]})
        for k in sorted(ib.keys() - ia.keys()):
            out.append({"change": "added", "kind": kind, "id": k, "after": ib[k]})
        for k in sorted(ia.keys() & ib.keys()):
            if ia[k] != ib[k]:
                fields = sorted(f for f in ia[k] if ia[k].get(f) != ib[k].get(f))
                out.append({"change": "modified", "kind": kind, "id": k, "fields": fields,
                            "before": {f: ia[k][f] for f in fields}, "after": {f: ib[k][f] for f in fields}})
    if parent.physical_regime != child.physical_regime and child.physical_regime != _derived_regime(child):
        out.append({"change": "modified", "kind": "physical_regime", "id": "physical_regime",
                    "before": parent.physical_regime, "after": child.physical_regime})
    for s in child.required_subsystems:
        if s not in parent.required_subsystems:
            out.append({"change": "added", "kind": "subsystem", "id": s})
    return out
