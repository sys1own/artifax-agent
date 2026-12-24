"""What a linked revision's follow-up actually asks to change (deterministic, zero LLM).

A revision may change only what the user asked for. The targeted parent items are derived from the follow-up and the answered
clarification questions: a parent item is targeted when a change clause names it (identifier, label or description words) or
when the user stated its new value with a unit. Every other constant, bound, constraint, objective and law stays exactly as
the sealed parent locked it; a change outside the targeted set is restored, or put to the user for explicit confirmation.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

from ..schemas.task_spec import TaskSpec
from ..service.expression_preflight import canonical_orchestration_rhs_key
from ..service.lineage import _HEADER_RE
from ..service.revision import changes_vs_parent, keep_parent_wording, same_unit, task_to_draft
from .provenance import _si, user_quantities

__all__ = ["Targets", "targeted_items", "restore_untargeted", "inherit_unchanged", "parent_diff", "inherited_keys",
           "expression_key", "unrequested_additions", "wants_change", "revision_guard", "sealed_parent",
           "only_asks_to_resume"]

# the whole parent design is being turned into something else: nothing of it is pinned
# The verb must act on the design as a whole: a "converter", "transformer" or "pivot" is a part, not a repurposing.
_REPURPOSE_RE = re.compile(
    r"\brepurpos(?:e|es|ed|ing)\b|"
    r"\b(?:adapt(?:ed|ing)?|convert(?:ed|ing)?|transform(?:ed|ing)?|redesign(?:ed|ing)?|rework(?:ed|ing)?|turn(?:ed|ing)?)"
    r"\s+(?:this|it|the\s+(?:(?:whole|entire|existing|current|same)\s+)?(?:design|project|concept))"
    r"(?:\s+(?:design|project|concept))?\s+into\b", re.I)
_NUMBER_WORDS = {"one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6",
                 "first": "1", "second": "2", "third": "3", "fourth": "4", "fifth": "5", "sixth": "6"}
_STOP = frozenset(
    "the a an of and or to in on for with be is are at by per as it its this that these those new current must should not "
    "than no limit limits constraint constraints bound bounds value values design variable variables hard requirement "
    "maximum minimum max min ceiling floor cap budget lower upper total_ keep same other all".split())
_CHANGE_RE = re.compile(
    r"\b(?:relax\w*|loosen\w*|tighten\w*|lower\w*|rais\w+|increas\w+|decreas\w+|reduc\w+|widen\w*|narrow\w*|chang\w+|set|"
    r"setting|replac\w+|remov\w+|drop\w*|delet\w+|thin(?:ner)?|thick(?:er|en)?|extend\w*|allow\w*|permit\w*|shrink\w*|"
    r"grow\w*|mov\w+|updat\w+|adjust\w*|revis\w+|modif\w+|switch\w*|use|instead|make|double|halve|cut|limit\w*\s+to|"
    r"smaller|larger|bigger|higher|to\s+(?=[-\d.]))\b", re.I)
_PINNED_RE = re.compile(
    r"\b(?:unchanged|keep(?:s|ing)?|same|fixed|preserv\w+|retain\w*|without\s+chang\w+|as\s+is|"
    r"do(?:es)?\s+not\s+(?:change|touch|modify)|don'?t\s+(?:change|touch|modify))\b", re.I)
_LOWER_RE = re.compile(r"\b(?:lower\w*|floor|minimum|min|thin(?:ner)?|smaller|downward|decreas\w+|reduc\w+|shrink\w*)\b", re.I)
_UPPER_RE = re.compile(r"\b(?:upper|maximum|max|thick(?:er|en)?|larger|bigger|higher|upward|rais\w+|increas\w+|grow\w*)\b", re.I)
_LAW_RE = re.compile(r"\b(?:law|equation|formula|model|relation|definition|expression|correlation|physics)\w*\b", re.I)
_CATEGORY = {
    "bound": re.compile(r"\b(?:bounds|ranges|box|variables)\b", re.I),
    "constraint": re.compile(r"\b(?:constraints|limits|requirements|thresholds)\b", re.I),
    "constant": re.compile(r"\b(?:constants|properties)\b", re.I),
}
_EVERY_RE = re.compile(r"\b(?:all|every|both|any)\b", re.I)
_CLAUSE_SPLIT_RE = re.compile(
    r"(?<=[A-Za-z0-9)\]])[.;!?](?=\s|$)|\n+|,\s*(?=(?:while|but|keeping|keep|and\s+keep|without|preserving)\b)|"
    r"\s+(?=(?:while\s+keeping|but\s+keep|but\s+do\s+not|and\s+keep)\b)", re.I)


def _words(text: str) -> list[str]:
    out = []
    for raw in re.findall(r"[a-z]+|\d+", re.sub(r"([a-z])([A-Z])", r"\1 \2", text or "").lower()):
        word = _NUMBER_WORDS.get(raw, raw)
        if len(word) > 4 and word.endswith("es") and word[:-2].endswith(("ss", "x", "ch", "sh")):
            word = word[:-2]
        elif len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
        out.append(word)
    return out


def expression_key(expr: Any) -> str:
    try:
        return canonical_orchestration_rhs_key(str(expr))
    except (ValueError, TypeError, KeyError):
        return re.sub(r"\s+", "", str(expr or ""))


@dataclass(frozen=True)
class _Item:
    kind: str                       # constant | bound | constraint | law | objective
    key: str
    names: tuple[str, ...]
    labels: tuple[tuple[str, ...], ...] = ()


@dataclass
class Targets:
    constants: set[str] = field(default_factory=set)
    bounds: set[tuple[str, str]] = field(default_factory=set)
    constraints: set[str] = field(default_factory=set)
    laws: set[str] = field(default_factory=set)
    objectives: set[str] = field(default_factory=set)
    everything: bool = False        # the follow-up repurposes the parent: every item may change
    quantities: list[Any] = field(default_factory=list)     # quantities the user stated with a unit
    text: str = ""                                          # whitespace-free user text (a law written out by the user)

    def states(self, value: float, unit: str) -> bool:
        si, dim = _si(float(value), unit)
        return any(q.unit is not None and q.matches(si, dim) for q in self.quantities)

    def wrote(self, expr: Any) -> bool:
        compact = re.sub(r"\s+", "", str(expr or ""))
        return bool(compact) and bool(re.search(r"[*/^+\-(]", compact)) and compact in self.text


class _Draft:
    """A TaskSpecDraft seen with the planner's field names (`constants`)."""

    def __init__(self, draft: Any, **update: Any) -> None:
        self._draft = draft
        self.design_variables = list(update.get("design_variables", draft.design_variables))
        self.objectives = list(update.get("objectives", draft.objectives))
        self.constraints = list(update.get("constraints", draft.constraints))
        self.constants = list(update.get("constants", draft.global_constants))
        self.governing_equations = list(update.get("governing_equations", draft.governing_equations))

    def model_copy(self, *, update: Mapping[str, Any]) -> "_Draft":
        return _Draft(self._draft, **{**{"design_variables": self.design_variables, "objectives": self.objectives,
                                         "constraints": self.constraints, "constants": self.constants,
                                         "governing_equations": self.governing_equations}, **update})

    def draft(self) -> Any:
        return self._draft.model_copy(update={
            "design_variables": tuple(self.design_variables), "objectives": tuple(self.objectives),
            "constraints": tuple(self.constraints), "global_constants": tuple(self.constants),
            "governing_equations": tuple(self.governing_equations)})


def _get(item: Any, *names: str) -> Any:
    for name in names:
        value = item.get(name) if isinstance(item, Mapping) else getattr(item, name, None)
        if value is not None:
            return value
    return None


def _list(spec: Any, *names: str) -> list[Any]:
    return list(_get(spec, *names) or ())


def _short(port: Any) -> str:
    return str(port).rsplit(".", 1)[-1]


def _label(*texts: str) -> tuple[str, ...]:
    words = [w for t in texts for w in _words(t)]
    return tuple(dict.fromkeys(w for w in words if w not in _STOP and (len(w) > 2 or w.isdigit())))


def _goal_phrase(symbol: str, goal: str, symbols: set[str]) -> tuple[str, ...]:
    """The words the parent's goal used to introduce this symbol's family ("layer thicknesses d_1 and d_2")."""
    family = symbol.split("_", 1)[0]
    members = sorted((s for s in symbols if s.split("_", 1)[0] == family), key=len, reverse=True) or [symbol]
    skip = {s.lower() for s in symbols}
    first: tuple[int, list[str]] | None = None
    for member in members:
        for m in re.finditer(rf"(?<![A-Za-z0-9_]){re.escape(member)}(?![A-Za-z0-9_])", goal or ""):
            before = re.split(r"[.;:,\n=<>()\[\]]", goal[:m.start()])[-1]
            words = [w for w in _words(before) if w not in _STOP and len(w) > 2 and w not in skip]
            if words:     # an occurrence inside a formula ("2*pi*R*H") introduces nothing: look further
                if first is None or m.start() < first[0]:
                    first = (m.start(), words)
                break
    if first is None:
        return ()
    index = tuple(re.findall(r"\d+", symbol))
    return tuple(dict.fromkeys([*first[1][-3:], *index]))


def _items(parent: Any, goal: str) -> list[_Item]:
    constants = _list(parent, "global_constants", "constants")
    variables = _list(parent, "design_variables")
    symbols = {str(_get(x, "name")) for x in (*constants, *variables)}
    out: list[_Item] = []
    for c in constants:
        name = str(_get(c, "name"))
        out.append(_Item("constant", name, (name,), (_label(name), _goal_phrase(name, goal, symbols))))
    for v in variables:
        name = str(_get(v, "name"))
        out.append(_Item("bound", name, (name,), (_label(name), _goal_phrase(name, goal, symbols))))
    for k in _list(parent, "constraints"):
        cid = str(_get(k, "constraint_id", "id"))
        metric = _short(_get(k, "metric_port", "metric"))
        out.append(_Item("constraint", cid, (cid, metric),
                         (_label(str(_get(k, "description") or "")), _label(metric), _label(cid))))
    seen: set[str] = set()
    for eq in _list(parent, "governing_equations"):
        symbol = str(_get(eq, "lhs_expr", "lhs") or "").strip()
        eid = str(_get(eq, "equation_id", "id") or symbol)
        seen.add(symbol)
        out.append(_Item("law", symbol, (symbol, eid), (_label(str(_get(eq, "description") or "")), _label(symbol))))
    for o in _list(parent, "objectives"):
        oid = str(_get(o, "objective_id", "id"))
        metric = _short(_get(o, "metric_port", "metric"))
        out.append(_Item("objective", oid, (oid, metric), (_label(metric), _label(re.sub(r"^(?:min|max)\w*?_", "", oid)))))
        if _get(o, "definition_expr") and metric not in seen:
            seen.add(metric)
            out.append(_Item("law", metric, (metric,), (_label(metric),)))
    for k in _list(parent, "constraints"):
        metric = _short(_get(k, "metric_port", "metric"))
        if _get(k, "definition_expr") and metric not in seen:
            seen.add(metric)
            out.append(_Item("law", metric, (metric,), (_label(metric),)))
    return out


def _named(item: _Item, clause: str, words: set[str]) -> bool:
    for name in item.names:
        if len(name) == 1:
            # "H < 2", "H in [..]", "H ∈ ..", "bound of/on/for H", "of H": the letter is used as a symbol
            if re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?=\s*(?:<|>|=|≤|≥|∈|bound|range|in\s*\[))|"
                         rf"(?:\bof|\bon|`|\b(?:bound|range)\s+for)\s*{re.escape(name)}(?![A-Za-z0-9_])", clause):
                return True
        elif re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", clause):
            return True
    for label in item.labels:
        digits = [w for w in label if w.isdigit()]
        alpha = [w for w in label if not w.isdigit()]
        if alpha and all(d in words for d in digits) and sum(w in words for w in alpha) >= min(2, len(alpha)):
            return True
    return False


def _ends(clause: str) -> tuple[str, ...]:
    lower, upper = bool(_LOWER_RE.search(clause)), bool(_UPPER_RE.search(clause))
    if lower and not upper:
        return ("lo",)
    if upper and not lower:
        return ("hi",)
    return ("lo", "hi")


def targeted_items(parent: Any, statements: Sequence[str], answered: Iterable[tuple[str, str]] = (),
                   goal_text: str = "") -> Targets:
    """Parent items the follow-up (`statements`: the user's own messages) and the answered questions target."""
    items = _items(parent, goal_text)
    out = Targets()
    user_text = "\n".join(statements)
    out.quantities = user_quantities(user_text + "\n" + "\n".join(a for _q, a in answered))
    out.text = re.sub(r"\s+", "", user_text)
    out.everything = any(_REPURPOSE_RE.search(c) and not _PINNED_RE.search(c) for c in _clauses(statements))
    clauses: list[tuple[str, bool]] = []
    for text in statements:
        clauses += [(c.strip(), False) for c in _CLAUSE_SPLIT_RE.split(text) if c and c.strip()]
    for question, answer in answered:
        if _PINNED_RE.search(answer):
            clauses.append((f"{answer} {question}", False))
        else:
            clauses.append((f"{question} {answer}", True))       # answering a question is asking for that change

    pinned: set[tuple[str, str]] = set()
    hits: dict[tuple[str, str], set[str]] = {}
    for clause, is_answer in clauses:
        keep = bool(_PINNED_RE.search(clause)) and not is_answer
        change = is_answer or bool(_CHANGE_RE.search(clause))
        words = set(_words(clause))
        named = [item for item in items if _named(item, clause, words)]
        if keep:
            pinned.update((i.kind, i.key) for i in named)
            continue
        if not change:
            continue
        for item in named:
            if item.kind == "law" and not _LAW_RE.search(clause):
                continue                      # naming a quantity does not ask to rewrite the law that computes it
            ends: tuple[str, ...] = ()
            if item.kind == "bound":
                stated_range = re.search(rf"(?<![A-Za-z0-9_]){re.escape(item.key)}\s*(?:in|∈)\s*\[", clause)
                ends = ("lo", "hi") if stated_range else _ends(clause)    # a written interval states both ends
            hits.setdefault((item.kind, item.key), set()).update(ends)
        for kind, pattern in _CATEGORY.items():
            if not pattern.search(clause) or any(i.kind == kind for i in named):
                continue
            members = [i for i in items if i.kind == kind]
            if len(members) == 1 or _EVERY_RE.search(clause):
                for item in members:
                    hits.setdefault((kind, item.key), set()).update(_ends(clause) if kind == "bound" else ())
    for (kind, key), ends in hits.items():
        if (kind, key) in pinned:
            continue
        if kind == "bound":
            out.bounds.update((key, end) for end in ends)
        else:
            {"constant": out.constants, "constraint": out.constraints, "law": out.laws,
             "objective": out.objectives}[kind].add(key)
    return out


def _fmt(value: Any) -> str:
    return f"{value:g}" if isinstance(value, (int, float)) else str(value)


def _unit(unit: Any) -> str:
    return "" if str(unit).strip() in ("", "1", "None") else f" {unit}"


def _same_value(a: float, ua: str, b: float, ub: str) -> bool:
    x, y = _si(float(a), ua)[0], _si(float(b), ub)[0]
    return abs(x - y) <= 1e-9 * max(abs(x), abs(y))


def _rhs(con: Any) -> str:
    return con.rhs_expr if con.rhs_expr else f"{con.threshold:g}{_unit(con.unit_expr)}"


def _same_limit(a: Any, b: Any) -> bool:
    if a.comparator != b.comparator or _short(a.metric_port) != _short(b.metric_port):
        return False
    if a.rhs_expr or b.rhs_expr:
        return bool(a.rhs_expr and b.rhs_expr) and expression_key(a.rhs_expr) == expression_key(b.rhs_expr)
    return _same_value(a.threshold, a.unit_expr, b.threshold, b.unit_expr)


def restore_untargeted(parent: Any, cand: Any, targets: Targets) -> tuple[Any, list[str]]:
    """(the candidate with every untargeted parent item put back, what had been changed). `parent` is a TaskSpecDraft."""
    if targets.everything:
        return cand, []
    changes: list[str] = []

    constants = list(cand.constants)
    by_name = {c.name: i for i, c in enumerate(constants)}
    for p in parent.global_constants:
        if p.name in targets.constants:
            continue
        i = by_name.get(p.name)
        if i is None:
            constants.append(p)
            changes.append(f"constant {p.name} = {_fmt(p.value)}{_unit(p.unit_expr)} removed")
        elif not _same_value(p.value, p.unit_expr, constants[i].value, constants[i].unit_expr) \
                and not targets.states(constants[i].value, constants[i].unit_expr):
            changes.append(f"constant {p.name}: {_fmt(p.value)} -> {_fmt(constants[i].value)}{_unit(constants[i].unit_expr)}")
            constants[i] = p

    variables = list(cand.design_variables)
    by_name = {v.name: i for i, v in enumerate(variables)}
    for p in parent.design_variables:
        i = by_name.get(p.name)
        if i is None:
            if not {(p.name, "lo"), (p.name, "hi")} & targets.bounds:
                variables.append(p)
                changes.append(f"design variable {p.name} removed")
            continue
        update: dict[str, Any] = {}
        for end, side in (("lo", "lower"), ("hi", "upper")):
            old, new = getattr(p, end), getattr(variables[i], end)
            if _same_value(old, p.unit_expr, new, variables[i].unit_expr) or (p.name, end) in targets.bounds \
                    or targets.states(new, variables[i].unit_expr):
                continue
            changes.append(f"{p.name} {side} bound: {_fmt(old)} -> {_fmt(new)}{_unit(variables[i].unit_expr)}")
            update[end] = _si(float(old), p.unit_expr)[0] / (_si(1.0, variables[i].unit_expr)[0] or 1.0)
        if update:
            variables[i] = variables[i].model_copy(update=update)

    constraints = list(cand.constraints)
    used: set[int] = set()
    for p in parent.constraints:
        metric = _short(p.metric_port)
        i = next((n for n, c in enumerate(constraints) if n not in used and c.constraint_id == p.constraint_id), None)
        if i is None:
            i = next((n for n, c in enumerate(constraints) if n not in used and _short(c.metric_port) == metric
                      and c.comparator[0] == p.comparator[0]), None)
        if i is None:
            if p.constraint_id not in targets.constraints:
                constraints.append(p)
                used.add(len(constraints) - 1)
                changes.append(f"constraint {metric} {p.comparator} {_rhs(p)} removed")
            continue
        used.add(i)
        new = constraints[i]
        if p.constraint_id in targets.constraints or _same_limit(p, new):
            continue
        if new.threshold is not None and targets.states(new.threshold, new.unit_expr):
            continue
        changes.append(f"constraint {metric}: {p.comparator} {_rhs(p)} -> {new.comparator} {_rhs(new)}")
        constraints[i] = p

    objectives = list(cand.objectives)
    for p in parent.objectives:
        metric = _short(p.metric_port)
        i = next((n for n, o in enumerate(objectives)
                  if o.objective_id == p.objective_id or _short(o.metric_port) == metric), None)
        if p.objective_id in targets.objectives:
            continue
        if i is None:
            objectives.append(p)
            changes.append(f"objective {p.direction.lower()} {metric} removed")
        elif objectives[i].direction != p.direction or _short(objectives[i].metric_port) != metric:
            changes.append(f"objective {p.direction.lower()} {metric} -> {objectives[i].direction.lower()} "
                           f"{_short(objectives[i].metric_port)}")
            objectives[i] = p

    equations = list(cand.governing_equations)
    for p in parent.governing_equations:
        lhs = p.lhs_expr.strip()
        i = next((n for n, e in enumerate(equations) if e.lhs_expr.strip() == lhs), None)
        if i is None:
            i = next((n for n, e in enumerate(equations) if e.equation_id == p.equation_id), None)
        if lhs in targets.laws:
            continue
        if i is None:
            equations.append(p)
            changes.append(f"law {lhs} = {p.rhs_expr} removed")
        elif (expression_key(equations[i].rhs_expr) != expression_key(p.rhs_expr)
              or equations[i].lhs_expr.strip() != lhs) and not targets.wrote(equations[i].rhs_expr):
            changes.append(f"law {lhs} = {p.rhs_expr} -> {equations[i].lhs_expr} = {equations[i].rhs_expr}")
            equations[i] = p

    restored_objectives, restored_constraints = [], []
    for kind, items, key, source, sink in (
            ("objective", objectives, "objective_id", parent.objectives, restored_objectives),
            ("constraint", constraints, "constraint_id", parent.constraints, restored_constraints)):
        definitions = {getattr(p, key): p for p in source}
        for item in items:
            p = definitions.get(getattr(item, key))
            old = getattr(p, "definition_expr", None) if p is not None else None
            if old and _short(item.metric_port) not in targets.laws and _short(item.metric_port) == _short(p.metric_port):
                new = item.definition_expr
                if new is None:
                    item = item.model_copy(update={"definition_expr": old})
                elif expression_key(new) != expression_key(old) and not targets.wrote(new):
                    changes.append(f"definition {_short(item.metric_port)} = {old} -> {new}")
                    item = item.model_copy(update={"definition_expr": old})
            sink.append(item)
    restored = cand.model_copy(update={"constants": constants, "design_variables": variables,
                                       "constraints": restored_constraints, "objectives": restored_objectives,
                                       "governing_equations": equations})
    return restored, list(dict.fromkeys(changes))


def _used_names(cand: Any) -> set[str]:
    texts = [e.rhs_expr for e in cand.governing_equations]
    texts += [t for item in (*cand.objectives, *cand.constraints)
              for t in (getattr(item, "definition_expr", None), getattr(item, "rhs_expr", None)) if t]
    return {name for text in texts for name in re.findall(r"[A-Za-z_]\w*", str(text))}


def inherit_unchanged(parent: Any, cand: Any) -> Any:
    """Copy the parent's own entry, wording included, wherever the revision changed nothing but words. An added constant
    nothing computes with, and a definition that only repeats the parent's law, are not changes either."""
    known = {c.name for c in parent.global_constants}
    used = _used_names(cand)
    cand = cand.model_copy(update={"constants": [c for c in cand.constants if c.name in known or c.name in used]})
    laws = {e.lhs_expr.strip(): expression_key(e.rhs_expr) for e in parent.governing_equations}
    plain = {o.objective_id for o in parent.objectives if not o.definition_expr}
    cand = cand.model_copy(update={"objectives": [
        o.model_copy(update={"definition_expr": None})
        if o.objective_id in plain and o.definition_expr
        and laws.get(_short(o.metric_port)) == expression_key(o.definition_expr) else o
        for o in cand.objectives]})
    worded = keep_parent_wording(parent, cand)
    update: dict[str, Any] = {"constants": list(worded.constants), "design_variables": list(worded.design_variables),
                              "objectives": list(worded.objectives), "constraints": list(worded.constraints),
                              "governing_equations": list(worded.governing_equations), "task_id": parent.task_id}
    if hasattr(cand, "regime"):
        update["regime"] = parent.physical_regime[:400]
        known = {s.lower() for s in parent.required_subsystems}
        added = len(cand.constants) > len(parent.global_constants) or len(cand.constraints) > len(parent.constraints) \
            or len(cand.design_variables) > len(parent.design_variables)
        extra = [s for s in cand.subsystems if s.lower() not in known] if added else []
        update["subsystems"] = [*parent.required_subsystems, *extra][:12]
    return cand.model_copy(update=update)


def revision_guard(parent_goal: str) -> Any:
    """The service layer's guard for a goal-mode revision: revert every change the directive did not ask for."""
    def guard(parent: Any, child: Any, directive: str) -> tuple[Any, list[str]]:
        targets = targeted_items(parent, [directive], (), parent_goal)
        cand = _Draft(child)
        restored, reverted = restore_untargeted(parent, cand, targets)
        return restored.draft(), reverted

    return guard


def parent_diff(parent: Any, child: Any) -> list[str]:
    """The deterministic numeric parent -> child diff, one readable line per real change."""
    def show(kind: str, x: Mapping[str, Any]) -> str:
        if kind == "constant":
            return f"constant {x['name']} = {_fmt(x['value'])}{_unit(x['unit_expr'])}"
        if kind == "design_variable":
            return f"design variable {x['name']} in [{_fmt(x['lo'])}, {_fmt(x['hi'])}]{_unit(x['unit_expr'])}"
        if kind == "objective":
            return f"objective {x['direction'].lower()} {x['metric_port']}"
        if kind == "constraint":
            rhs = x["rhs_expr"] or f"{_fmt(x['threshold'])}{_unit(x['unit_expr'])}"
            return f"constraint {x['metric_port']} {x['comparator']} {rhs}"
        return f"law {x['lhs_expr']} = {x['rhs_expr']}"

    labels = {"lo": "lower bound", "hi": "upper bound", "value": "value", "threshold": "limit"}
    out: list[str] = []
    for change in changes_vs_parent(parent, child):
        kind = change["kind"]
        if kind in ("physical_regime", "subsystem"):
            continue
        if change["change"] in ("added", "removed"):
            entry = change["after"] if change["change"] == "added" else change["before"]
            out.append(f"{change['change']} {show(kind, entry)}")
            continue
        for name in change["fields"]:
            if name in ("description", "hypervolume_ref", "rel_tolerance") or (
                    name == "unit_expr" and same_unit(change["before"][name], change["after"][name])):
                continue
            unit = ""
            if name in ("lo", "hi", "value", "threshold"):
                source = child.global_constants if kind == "constant" else (
                    child.design_variables if kind == "design_variable" else child.constraints)
                key = {"constant": "name", "design_variable": "name", "constraint": "constraint_id"}[kind]
                unit = next((_unit(x.unit_expr) for x in source if getattr(x, key) == change["id"]), "")
            out.append(f"{change['id']} {labels.get(name, name)}: {_fmt(change['before'][name])} -> "
                       f"{_fmt(change['after'][name])}{unit}")
    return out


def inherited_keys(parent: Any) -> set[str]:
    """Canonical keys of every expression the sealed parent already carries (verbatim inheritance is not new physics)."""
    exprs: list[str] = []
    for eq in parent.governing_equations:
        exprs += [eq.lhs_expr, eq.rhs_expr]
    for item in (*parent.objectives, *parent.constraints):
        exprs += [x for x in (getattr(item, "definition_expr", None), getattr(item, "rhs_expr", None)) if x]
    return {expression_key(x) for x in exprs}


_ADD_RE = re.compile(
    r"\b(?:add\w*|includ\w+|introduc\w+|new|also|account\w*|model(?:l?ing)?|address\w*|budget\w*|gap|another|extra|"
    r"additional|incorporat\w+|impos\w+|enforc\w+|requir\w+|consider\w*|optimi[sz]\w+|minimi[sz]\w+|"
    r"maximi[sz]\w+|fill\s+in|see\s+fit)\b", re.I)


def _clauses(statements: Sequence[str]) -> list[str]:
    return [c.strip() for text in statements for c in _CLAUSE_SPLIT_RE.split(text) if c and c.strip()]


def wants_change(statements: Sequence[str]) -> bool:
    return any(_CHANGE_RE.search(c) and not _PINNED_RE.search(c) for c in _clauses(statements))


_OBJECTIVE_ASK_RE = re.compile(r"\b(?:minimi[sz]\w*|maximi[sz]\w*|optimi[sz]\w*|objective\w*|trade[- ]?off|pareto|as \w+ as possible)\b", re.I)


_BUDGET_TALK_RE = re.compile(
    r"(?:\b(?:rais(?:e|ed|ing)|increas(?:e|ed|ing)|sett?(?:ing)?|add(?:ing)?|us(?:e|ing)|with)\s+)?(?:\b(?:the|a|an)\s+)?"
    r"(?:\b(?:new|updated|raised|higher|increased|larger|bigger|more|extra)\s+)?\b(?:budget|cost|spend(?:ing)?|token)"
    r"(?:\s+(?:cap|limit|ceiling))?(?:\s*(?:of|to|at|=)\s*\$?\s*\d+(?:\.\d+)?)?|\$\s*\d+(?:\.\d+)?"
    r"|\b\d+\s+(?:more\s+|extra\s+)?cycles?\b", re.I)
_DESIGN_WORD_RE = re.compile(
    r"\d|[<>=\u2264\u2265]|\b(?:improv\w+|better|objective|material|long(?:er)?|short(?:er)?|light(?:er)?|heav\w+|"
    r"strong\w*|stiff\w*|cheap\w*|compact\w*)\b", re.I)


_RESUME_ONLY_RE = re.compile(
    r"\W*(?:please\s+)?(?:resume|continue|carry\s+on|keep\s+going|restart|retry|rerun)"
    r"(?:\W+(?:it|this|that|the|a|an|my|previous|last|same|run|job|optimi[sz]ation|again|now|please|with|and))*\W*", re.I)


def only_asks_to_resume(directive: str) -> bool:
    """True when the whole message asks to carry a run on ("resume this run with a bigger budget"): it states no task."""
    return _RESUME_ONLY_RE.fullmatch(_BUDGET_TALK_RE.sub(" ", directive or "").strip()) is not None


def asks_for_no_change(directive: str, parent_task_spec: Mapping[str, Any] | None) -> bool:
    """True when a follow-up names no locked item, no number and no change ("resume this run"): nothing to revise."""
    text = _BUDGET_TALK_RE.sub(" ", directive or "").strip()
    if not parent_task_spec or not (directive or "").strip():
        return False
    if _DESIGN_WORD_RE.search(text) or any(r.search(text) for r in (_CHANGE_RE, _ADD_RE, _REPURPOSE_RE)):
        return False
    constants = parent_task_spec.get("global_constants") or ()        # sealed: {name: [value, ...]}; draft: a list
    names = set(constants) if isinstance(constants, Mapping) else {str(x.get("name", "")) for x in constants}
    names |= {str(x.get(key, "")).rsplit(".", 1)[-1]
              for group, key in (("design_variables", "name"), ("constraints", "metric_port"),
                                 ("objectives", "metric_port"))
              for x in parent_task_spec.get(group) or ()}
    return not any(n and re.search(rf"(?<![A-Za-z0-9_]){re.escape(n)}(?![A-Za-z0-9_])", text) for n in names)


def unrequested_additions(parent: Any, child: Any, statements: Sequence[str],
                          answered: Iterable[tuple[str, str]] = ()) -> list[str]:
    """New limits, objectives, variables, constants or laws although neither the follow-up nor an answer asked for
    anything new."""
    asked = [c for c in _clauses(statements) if not _PINNED_RE.search(c)]
    asked += [f"{q} {a}" for q, a in answered]
    if any(_ADD_RE.search(c) or _REPURPOSE_RE.search(c) for c in asked):
        if any(_OBJECTIVE_ASK_RE.search(c) for c in asked):
            return []
        # "add a limit" does not ask for a new objective: that changes what is being optimised
        return [line for line in parent_diff(parent, child) if line.startswith("added objective")]
    return [line for line in parent_diff(parent, child)
            if line.startswith(("added constraint", "added objective", "added design variable", "added constant",
                                "added law"))]


def sealed_parent(task_spec: Mapping[str, Any]) -> tuple[Any, str]:
    """(the parent's sealed spec as a draft, the goal it was locked from)."""
    task = TaskSpec.model_validate(dict(task_spec))
    return task_to_draft(task), _HEADER_RE.sub("", task.raw_goal_text).strip()


_NEW_DESIGN_RE = re.compile(r"^\s*(?:please\s+)?(?:now\s+)?(?:design|create|build|develop|size|model|engineer|propose)\s+"
                            r"(?:me\s+)?(?:a|an)\b", re.I)
_PARENT_REF_RE = re.compile(
    r"\b(?:continu\w+|revis\w+|follow[- ]?up|linked|parent|inherit\w*|existing|previous|prior|current|same|unchanged|"
    r"keep\w*|these|its|(?:this|that)\s+(?:project|design|run|stack|model|system|spec\w*|solution|result|front|concept|one))\b",
    re.I)
# words any engineering request may share with any other
_COMMON_WORDS = frozenset(
    "design compact thermal steady state system model simple high efficiency performance low mass fill missing details "
    "choose reasonable values value bounds bound range ranges variable variables minimize minimise maximize maximise "
    "subject hard constraint constraints limit limits under with that this from into keeping keep total energy power "
    "temperature pressure flow heat cost weight small large maximum minimum between where must should".split())


def _distinctive(text: str) -> set[str]:
    return {w.rstrip("s") for w in re.findall(r"[a-z]{4,}", text.lower()) if w not in _COMMON_WORDS}


def starts_new_design(texts: Sequence[str], parent: Any, parent_goal: str) -> bool:
    """A request for an unrelated new design sent while a project happens to be tagged: it names none of the parent's
    symbols, shares none of its distinctive words and does not refer to it, so it is not a revision."""
    said = [t for t in texts if t and t.strip() and not t.startswith("Clarification answers:")]
    if not said or not _NEW_DESIGN_RE.match(said[0]):
        return False
    text = " ".join(said)
    if _PARENT_REF_RE.search(text):
        return False
    symbols = {v.name for v in parent.design_variables} | {c.name for c in parent.global_constants}
    symbols |= {e.lhs_expr.strip() for e in parent.governing_equations}
    if any(re.search(rf"(?<![A-Za-z0-9_]){re.escape(n)}(?![A-Za-z0-9_])", text) for n in symbols if len(n) > 1):
        return False
    return not _distinctive(said[0]) & _distinctive(parent_goal)
