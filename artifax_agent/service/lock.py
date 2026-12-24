"""Deterministic TaskSpec locking and dry-run validation (Layer 5, headless)."""
from __future__ import annotations

import math
import random
import re
from typing import Any, Iterable, Mapping

from ..control.input_normalizer import normalize_thousands
from ..schemas.engine_contract import CLAIM_SYMBOL_MAX, MAX_SYMBOL_LENGTH, swept_long_symbols
from ..schemas.errors import ConfigError

__all__ = ["placeholder_constants", "q7", "draft_to_task_spec", "validate_symbolic_constraints", "case_collisions", "check_numeric_fidelity",
           "check_variable_bound_fidelity", "undefined_symbols", "check_symbol_completeness", "FRACTIONAL_DIMENSION_HINT"]

FRACTIONAL_DIMENSION_HINT = (
    "exact rational SI exponents (for example kg^(1/2)*m^(-1)) are supported; write fractional powers in unit labels "
    "with explicit rational exponents such as kg^(1/2)/m")


def q7(unit: str) -> Any:
    """Parse an SI unit string into a normalized Q^7 dimension tuple (int for integers, (num, den) for rationals)."""
    from hypo_verify.ir.units import UnitError, parse_unit
    from ..schemas.task_spec import normalize_q7

    try:
        dim = parse_unit(unit).dim
    except (UnitError, ValueError) as exc:
        raise ConfigError("TASK_UNIT_UNPARSEABLE", f"{unit!r}: {exc}") from exc
    return normalize_q7(dim)


_UNIT_FACTOR_RE = re.compile(r"([A-Za-z_°µμΩ]+)(?:\^\s*(\(?)\s*(-?\d+(?:/\d+)?)\s*\)?)?")


def quotient_unit(unit: str) -> str:
    """`W m^-2 K^(-5/4)` -> `W/(m^2*K^(5/4))`, the same dimension without a minus sign. The verifier's number-fidelity gate
    reads the `-2` of a unit quoted in a claim as a figure of the user's that the form lost. Anything that is not a plain
    product with a negative exponent, or would not keep its dimension, is returned as written."""
    text = (unit or "").strip()
    if "^-" not in text.replace(" ", "") and "^(-" not in text.replace(" ", ""):
        return unit
    factors = list(_UNIT_FACTOR_RE.finditer(text))
    if "/" in _UNIT_FACTOR_RE.sub("", text) or re.sub(r"[\s*·]", "", _UNIT_FACTOR_RE.sub("", text)):
        return unit

    def power(symbol: str, exponent: str) -> str:
        return symbol if exponent == "1" else f"{symbol}^({exponent})" if "/" in exponent else f"{symbol}^{exponent}"

    up, down = [], []
    for match in factors:
        exponent = match.group(3) or "1"
        (down if exponent.startswith("-") else up).append(power(match.group(1), exponent.lstrip("-")))
    bottom = "*".join(down)
    out = f"{'*'.join(up) or '1'}/{f'({bottom})' if len(down) > 1 else bottom}"
    try:
        return out if q7(out) == q7(text) else unit
    except ConfigError:
        return unit


def _with_quotient_units(draft: Any) -> Any:
    """The draft with every unit spelled by `quotient_unit`."""
    changes: dict[str, Any] = {}
    for field in ("global_constants", "design_variables", "governing_equations", "objectives", "constraints"):
        items = tuple(getattr(draft, field, ()) or ())
        spelled = tuple(x.model_copy(update={"unit_expr": quotient_unit(x.unit_expr)})
                        if quotient_unit(x.unit_expr) != x.unit_expr else x for x in items)
        if any(a is not b for a, b in zip(items, spelled)):
            changes[field] = spelled
    return draft.model_copy(update=changes) if changes else draft


def validate_symbolic_constraints(task: Any) -> None:
    """Fail-closed lock-time check of every symbolic `rhs_expr`, `definition_expr`, and `governing_equations` entry."""
    from ..composition.rhs_expr import RhsError, validate_definitions_for_task, validate_rhs_for_task

    try:
        validate_rhs_for_task(task)
        validate_definitions_for_task(task)
    except RhsError as exc:
        if exc.code == "L1_UNIT_UNVERIFIABLE":
            check_symbol_completeness(task)  # a symbol nothing declares is the more fundamental report
        raise ConfigError(exc.code, exc.message) from exc


# ------------------------------------------------------------------------- v1.6 R2: symbol-completeness gate at INIT_LOCK
_BARE_SYMBOL_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*$")


def undefined_symbols(task: Any) -> dict[str, list[str]]:
    """`{where: [symbols]}` of every symbol a locked governing equation or `definition_expr` uses that nothing in the lock
    declares: not a design variable, a locked constant, a built-in constant, the `metric_port` of an objective or constraint,
    nor the bare left- or right-hand symbol of a governing equation (`R_s = rho * L / A` defines `R_s`).

    A balance that leaves `rho_Tb` or `A_s` undefined can never be encoded: the reasoning model has no value to bind, the
    deterministic implicit-balance route has an undefined symbol, and every attempt burns a cycle (v1.5 R2: one of five V-T3
    locks). The lock is the only place it can be repaired, because only the lock may invent or declare a locked quantity.
    A component output that has not been built yet can be named by declaring it as a metric or governing equation output."""
    from hypo_verify.ir.function_registry import BUILTIN_CONSTANTS
    from ..composition.rhs_expr import RhsError, rhs_symbols

    declared: set[str] = set(BUILTIN_CONSTANTS)
    declared |= {d.name for d in task.design_variables}
    declared |= set(task.global_constants)
    for item in (*task.objectives, *task.constraints):
        port = str(item.metric_port)
        declared.add(port)
        declared.add(port.rsplit(".", 1)[-1])
    eqs = list(getattr(task, "governing_equations", ()) or ())
    aliases = []
    for eq in eqs:
        left, right = (_BARE_SYMBOL_RE.fullmatch(s or "") for s in (eq.lhs_expr, eq.rhs_expr))
        if left and right:
            aliases.append((left[1], right[1]))
        elif left or right:
            declared.add((left or right)[1])
    changed = True
    while changed:
        before = len(declared)
        for left, right in aliases:
            if left in declared or right in declared:
                declared.update((left, right))
        changed = len(declared) > before
    out: dict[str, list[str]] = {}

    def scan(where: str, text: str | None) -> None:
        if not text:
            return
        try:
            missing = sorted(s for s in rhs_symbols(text) if s not in declared)
        except RhsError:
            return  # a parse defect is reported by validate_symbolic_constraints
        if missing:
            out[where] = missing

    for eq in eqs:
        scan(f"governing equation {eq.equation_id}", f"({eq.lhs_expr}) - ({eq.rhs_expr})")
    for o in task.objectives:
        scan(f"objective {o.objective_id} definition_expr", getattr(o, "definition_expr", None))
    for k in task.constraints:
        scan(f"constraint {k.constraint_id} definition_expr", getattr(k, "definition_expr", None))
        scan(f"constraint {k.constraint_id} rhs_expr", getattr(k, "rhs_expr", None))
    return out


def check_symbol_completeness(task: Any) -> None:
    """Raise `TASK_UNDEFINED_SYMBOL` naming every undeclared symbol (see `undefined_symbols`)."""
    missing = undefined_symbols(task)
    if not missing:
        return
    detail = "; ".join(f"{where}: {', '.join(syms)}" for where, syms in list(missing.items())[:6])
    names = sorted({s for syms in missing.values() for s in syms})
    raise ConfigError(
        "TASK_UNDEFINED_SYMBOL",
        f"symbols with no definition in the lock ({detail}). Declare each of {', '.join(names[:8])} as a design variable, a "
        "global constant (with its value and unit), or define it by its own governing equation `symbol = expression` over "
        "declared symbols; never leave a physical property or geometry symbol undefined. Prefer defining it, keeping the "
        "equation: an outlet or intermediate state from its balance, a coefficient from its standard correlation over "
        "declared symbols. Only when no such relation exists and the goal states no value, delete the equation that uses "
        "it rather than inventing a value")


def independent_problems(task: Any) -> list[tuple[list[str], list[str]]]:
    """`[(design variables, metrics)]` for each part of the lock that shares no quantity with the rest.

    Parts are the connected components of the graph the lock's own relations draw (definitions, symbolic limits, governing
    equations). A part counts as a whole design problem of its own only when it has a design variable, its own objective
    and its own limit: separate objectives or limits of one system often touch separate variables. A metric no relation
    mentions may be the law still to be found that joins the parts, so then nothing is concluded."""
    from ..composition.rhs_expr import RhsError, rhs_symbols

    relations: list[set[str]] = []

    def relate(port: str, *texts: str | None) -> None:
        for text in texts:
            if not text:
                continue
            try:
                symbols = set(rhs_symbols(text)) - {"pi", "e"}
            except RhsError:
                continue
            relations.append(symbols | ({port} if port else set()))

    metrics = []
    for item in (*task.objectives, *task.constraints):
        port = str(item.metric_port).rsplit(".", 1)[-1]
        metrics.append(port)
        relate(port, getattr(item, "definition_expr", None), getattr(item, "rhs_expr", None))
    for eq in getattr(task, "governing_equations", ()) or ():
        relate("", f"({eq.lhs_expr}) - ({eq.rhs_expr})")
    design = {d.name for d in task.design_variables}
    related = set().union(*relations) if relations else set()
    if any(m not in related and m not in design and m not in _constant_values(task) for m in metrics):
        return []
    root: dict[str, str] = {}

    def find(x: str) -> str:
        while root.setdefault(x, x) != x:
            root[x] = root[root[x]]
            x = root[x]
        return x

    for group in relations:
        first = None
        for name in sorted(group):
            if first is None:
                first = find(name)
            else:
                root[find(name)] = first
    parts: dict[str, tuple[set[str], set[str]]] = {}
    for name in design:
        parts.setdefault(find(name), (set(), set()))[0].add(name)
    for port in metrics:
        if port in related:
            parts.setdefault(find(port), (set(), set()))[1].add(port)
    objectives = {str(o.metric_port).rsplit(".", 1)[-1] for o in task.objectives}
    limits = {str(c.metric_port).rsplit(".", 1)[-1] for c in task.constraints}
    found = [(sorted(v), sorted(m)) for v, m in parts.values() if v and m & objectives and m & limits]
    return sorted(found) if len(found) > 1 else []


def check_single_task(task: Any) -> None:
    """Raise `TASK_DISJOINT_PROBLEMS` when the lock merges design problems that have nothing to do with each other."""
    parts = independent_problems(task)
    if not parts:
        return
    listed = "; ".join(f"({', '.join(v[:4])} -> {', '.join(m[:4])})" for v, m in parts[:4])
    raise ConfigError(
        "TASK_DISJOINT_PROBLEMS",
        f"the request holds {len(parts)} independent design problems that share no quantity: {listed}. "
        "Run one design task per run: send each problem as its own request.")


def case_collisions(names: Iterable[str]) -> list[tuple[str, str]]:
    """Pairs of distinct identifiers that differ only by letter case (the verifier's alias-collision rule: `W`/`w`)."""
    seen: dict[str, str] = {}
    out: list[tuple[str, str]] = []
    for n in names:
        k = n.lower()
        if k in seen and seen[k] != n:
            out.append((seen[k], n))
        else:
            seen.setdefault(k, n)
    return out


def sealed_names(spec: Any) -> frozenset[str]:
    """Identifiers already sealed in a parent specification (a TaskSpec, a draft, their JSON form, or None)."""
    if spec is None:
        return frozenset()
    data = spec if isinstance(spec, Mapping) else spec.model_dump(mode="json")
    names: set[str] = set(data.get("global_constants") or ()) if isinstance(data.get("global_constants"), Mapping) \
        else {str(c.get("name")) for c in data.get("global_constants") or ()}
    names |= {str(d.get("name")) for d in data.get("design_variables") or ()}
    names |= {str(x.get("metric_port")).rsplit(".", 1)[-1] for key in ("objectives", "constraints")
              for x in data.get(key) or ()}
    names |= {str(e.get("lhs_expr")).strip() for e in data.get("governing_equations") or ()}
    return frozenset(names)


def _check_symbol_length(draft: Any, inherited: frozenset[str] = frozenset()) -> None:
    """Reject a name the verifier cannot read at INIT_LOCK, where Call 2 can still shorten it, instead of letting every
    later cycle that sweeps it be refused. `inherited` names are already sealed in a parent project."""
    carried = [x.name for x in (*draft.design_variables, *draft.global_constants)
               if len(x.name) > MAX_SYMBOL_LENGTH]                              # the envelope's own pattern
    long = sorted({*carried, *swept_long_symbols(draft, CLAIM_SYMBOL_MAX)} - inherited)
    if long:
        limit = MAX_SYMBOL_LENGTH if set(long) <= set(carried) else CLAIM_SYMBOL_MAX
        raise ConfigError("TASK_SYMBOL_TOO_LONG",
                          f"identifiers longer than {limit} characters cannot be read by the verifier "
                          f"({', '.join(long[:4])}); rename them to at most {limit} characters "
                          "(for example beta_R instead of resistance_temperature_coefficient)")


def _check_case_uniqueness(draft: Any) -> None:
    ports = [o.metric_port for o in draft.objectives] + [k.metric_port for k in draft.constraints]
    names = ([d.name for d in draft.design_variables] + [c.name for c in draft.global_constants]
             + [p for p in ports if "." not in p])
    pairs = case_collisions(dict.fromkeys(names))
    if pairs:
        shown = ", ".join(f"{a} / {b}" for a, b in pairs[:4])
        raise ConfigError("TASK_SYMBOL_CASE_COLLISION",
                          f"identifiers that differ only by letter case collide in the verifier ({shown}); rename them "
                          "to differ by more than case (for example W_base and w_ch, T_wall and t_wall_thick)")


_NUM = r"(?<![A-Za-z_0-9.])(\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)"
_FRACTION_RE = re.compile(_NUM + r"\s*/\s*(\d+(?:\.\d+)?)(?![A-Za-z_0-9(])")
_NUMBER_RE = re.compile(_NUM + r"(?:\s*([A-Za-z\u00b0%][A-Za-z0-9_/^*.\-]{0,14}))?")
_TIME_AND_ANGLE = (60.0, 3600.0, 86400.0, math.pi / 180.0, 180.0 / math.pi)
# a LaTeX-style scientific literal states ONE number: `2.5 \\times 10^{-7}`, `2.5\\cdot10^{-7}`, `2.5 x 10^-7`, `2.5 * 10^{-7}`
_SCI_RE = re.compile(r"(?<![A-Za-z_0-9.])(\d+(?:\.\d+)?)\s*(?:\\times|\\cdot|\u00d7|\u22c5|\*|x)\s*10\s*\^\s*\{?\s*([+-]?\d+)\s*\}?")
# a unit typeset as a LaTeX text group right after a number: `0.25\\ \\text{mW}`, `0.39\\,\\mathrm{pm}`
_TEXT_UNIT_RE = re.compile(r"(?<![A-Za-z_0-9.])(\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s*(?:\\[ ,;:!]|~|\s)*"
                           r"\\(?:text|mathrm|textrm|rm)\s*\{\s*([A-Za-z\u00b0%\u00b5\u03bc][A-Za-z0-9_/^*.\-]{0,14})\s*\}")
# an exponent such as `K^{5/4}`, `K^(-5/4)` or `s^-1/2` is a power of a unit, never a value stated by the goal
_EXPONENT_CONTEXT_RE = re.compile(r"\^\s*[({]?\s*[+-]?\s*$")


def _normalize_scientific_notation(text: str) -> str:
    """Collapse `a x 10^b` literals to the single number `aeb` so the scan sees one value instead of `2.5` and `10`."""
    return _SCI_RE.sub(lambda m: f"{m.group(1)}e{int(m.group(2))}", text)


def _normalize_text_units(text: str) -> str:
    """Flatten `number \\text{unit}` to `number unit` so the unit-scale rule applies to the figure."""
    return _TEXT_UNIT_RE.sub(lambda m: f"{m.group(1)} {m.group(2)}", text)


def _expression_numbers(text: str) -> list[float]:
    vals: list[float] = []
    for fm in _FRACTION_RE.finditer(text):
        den = float(fm.group(2))
        if den:
            vals.append(float(fm.group(1)) / den)
    for m in re.finditer(r"\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", text):
        vals.append(float(m.group(0)))
    return vals


def _draft_numbers(draft: Any) -> list[float]:
    vals: list[float] = []
    for d in draft.design_variables:
        vals += [d.lo, d.hi]
        sc = _unit_factor(getattr(d, "unit_expr", None))  # v1.6: a bound locked in `mm` also states its SI value (a goal written in `m`)
        if sc not in (None, 0.0, 1.0):
            vals += [d.lo * sc, d.hi * sc]
    vals += [c.value for c in draft.global_constants]
    for c in draft.global_constants:
        sc = _unit_factor(getattr(c, "unit_expr", None))
        if sc not in (None, 0.0, 1.0):
            vals.append(c.value * sc)
    for o in draft.objectives:
        vals += [v for v in (o.target_value, o.hypervolume_ref) if v is not None]
        vals.extend(_expression_numbers(getattr(o, "definition_expr", None) or ""))
    for k in draft.constraints:
        if k.threshold is not None:
            vals.append(k.threshold)
        for text in (k.rhs_expr or "", k.description or "", getattr(k, "definition_expr", None) or ""):
            vals.extend(_expression_numbers(text))
    for eq in getattr(draft, "governing_equations", ()) or ():
        for text in (eq.lhs_expr or "", eq.rhs_expr or "", eq.description or ""):
            vals.extend(_expression_numbers(text))
    return [abs(float(v)) for v in vals if v is not None and math.isfinite(float(v))]


def _unit_factor(unit: str | None) -> float | None:
    if not unit:
        return None
    from hypo_verify.ir.units import UnitError, parse_unit
    try:
        u = parse_unit(unit)
        return float(u.scale)
    except (UnitError, ValueError, TypeError):
        return None


def placeholder_constants(draft: Any, goal_text: str) -> list[str]:
    """Dimensional constants locked as the bare placeholder `1` although the goal states no number equal to 1.

    A translator that cannot find a value in the goal fills `value = 1.0`; locking it would silently turn a physical
    property (a density, a voltage, a capacity floor) into unity and make the run solve a different, often infeasible,
    problem. The goal must state each constant's value (the planner is required to write them out)."""
    text = _normalize_text_units(_normalize_scientific_notation(normalize_thousands(goal_text)))
    if any(abs(float(m.group(1)) - 1.0) < 1e-9 for m in _NUMBER_RE.finditer(text)):
        return []
    out = []
    for c in draft.global_constants:
        if abs(float(c.value) - 1.0) < 1e-12 and (c.unit_expr or "").strip() not in ("", "1"):
            out.append(f"{c.name} = 1 {c.unit_expr}")
    return out[:6]


_ZERO_ASSIGNMENT_RE = re.compile(
    r"(?<![A-Za-z0-9_^])(?P<name>[A-Za-z_]\w*)\s*=\s*0(?:\.0+)?\s+(?P<unit>[A-Za-z%][A-Za-z0-9_/^*().\-]*)")


def _zero_premises_missing(draft: Any, text: str) -> list[tuple[str, str]]:
    """"m_dot = 0 kg/s" is a premise, not a figure that needs no home: the lock must carry it or say it."""
    from hypo_verify.ir.units import UnitError, parse_unit

    constants = getattr(draft, "global_constants", None) or getattr(draft, "constants", ()) or ()
    regime = getattr(draft, "physical_regime", "") or ""
    missing = []
    for m in _ZERO_ASSIGNMENT_RE.finditer(text):
        name, unit = m.group("name"), m.group("unit").rstrip(".,;:)-")
        try:
            parse_unit(unit)
        except (UnitError, ValueError, TypeError, KeyError):
            continue        # the word after "= 0" is prose, not a unit
        held = any(c.name == name and float(c.value) == 0.0 for c in constants) \
            or any(e.lhs_expr.strip() == name and e.rhs_expr.strip() in ("0", "0.0")
                   for e in getattr(draft, "governing_equations", ()) or ()) \
            or any(v.name == name and v.lo == 0.0 for v in getattr(draft, "design_variables", ()) or ()) \
            or bool(re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}\s*=\s*0(?![.\d]*[1-9])", regime))
        if not held:
            missing.append((name, unit))
    return list(dict.fromkeys(missing))


def _dropped_zero_premises(draft: Any, text: str) -> list[str]:
    return [f"{name} = 0 {unit} (lock it as a constant, or state it in physical_regime)"
            for name, unit in _zero_premises_missing(draft, text)]


def restore_zero_premises(draft: Any, goal_text: str) -> tuple[Any, list[str]]:
    """Put back, as a locked constant, an exact `name = 0 unit` premise the translator left out. The user wrote the name,
    the value and the unit, so nothing is chosen. A name the draft already uses for something else is left to be refused."""
    text = _normalize_text_units(_normalize_scientific_notation(normalize_thousands(goal_text)))
    used = {x.name for x in (*draft.global_constants, *draft.design_variables)}
    used |= {e.lhs_expr.strip() for e in draft.governing_equations}
    added = [(n, u) for n, u in _zero_premises_missing(draft, text) if n not in used and len(n) <= 48]
    if not added:
        return draft, []
    data = draft.model_dump(mode="json")
    data["global_constants"] += [{"name": n, "value": 0.0, "unit_expr": u} for n, u in added]
    return type(draft).model_validate(data), [f"{n} = 0 {u}" for n, u in added]


def check_numeric_fidelity(draft: Any, goal_text: str) -> list[str]:
    """Numeric literals the goal states that survive nowhere in the draft (P1-3): `S = 100/1089` locked as `6.38e-26`.

    A goal number is preserved when some draft value (bound, constant, threshold, rhs_expr literal) equals it up to a
    decade, a time or angle unit factor, or the scale of the unit written next to it. Bare integers without a unit (counts,
    list indices, years) are ignored, so the gate only fires on a value that was changed or dropped."""
    have = _draft_numbers(draft)
    if not have:
        return []
    # a figure the lock keeps in its own sealed regime text ("... at 20 km") is stated, not dropped
    have += [abs(float(x)) for x in re.findall(r"\d+(?:\.\d+)?", getattr(draft, "physical_regime", "") or "")]
    text = "\n".join(re.sub(r"^\s*\(?\d+[.)]\s", "", ln) for ln in normalize_thousands(goal_text).splitlines())
    text = _normalize_text_units(_normalize_scientific_notation(text))

    def preserved(g: float, unit: str | None) -> bool:
        if g == 0.0 or (unit is None and abs(abs(g) - math.pi) <= 5e-5):   # pi is built in: it needs no declaration
            return True
        # a bare figure must survive EXACTLY (live L-A3d: the old any-decade rule let 0.005 be "kept" by a variable bound 5
        # and 20 by 0.002, so R_0, k_w, R_ref and M_ref all drifted unnoticed); a figure written with a unit may also appear
        # in that unit's SI scale (kPa, km, h, deg); never an arbitrary decade
        factors = [1.0]
        uf = _unit_factor(unit)
        if unit and uf not in (None, 0.0):
            factors += [uf, 1.0 / uf] + list(_TIME_AND_ANGLE) + [1.0 / f for f in _TIME_AND_ANGLE]
        return any(abs(v - abs(g) * f) <= 2e-3 * max(v, 1e-300) for v in have for f in factors)

    problems: list[str] = _dropped_zero_premises(draft, text)
    consumed: list[tuple[int, int]] = []
    for m in _FRACTION_RE.finditer(text):
        if _EXPONENT_CONTEXT_RE.search(text[max(0, m.start() - 6):m.start()]):
            consumed.append(m.span())
            continue
        a, b = float(m.group(1)), float(m.group(2))
        consumed.append(m.span())
        if b != 0 and not preserved(a / b, None):
            problems.append(f"{m.group(0).strip()} (= {a / b:.6g})")
    for m in _NUMBER_RE.finditer(text):
        if any(s <= m.start() < e for s, e in consumed) or _EXPONENT_CONTEXT_RE.search(text[max(0, m.start() - 6):m.start()]):
            continue
        raw, unit = m.group(1), (m.group(2) or "").rstrip(".,;:-/^*") or None
        g = float(raw)
        bare_int = re.fullmatch(r"\d+", raw) is not None
        if bare_int and _unit_factor(unit) is None:
            continue
        if not preserved(g, unit):
            problems.append(raw + (f" {unit}" if unit and _unit_factor(unit) is not None else ""))
    uniq = list(dict.fromkeys(problems))
    return (uniq + check_variable_bound_fidelity(draft, goal_text))[:6]


# ---------------------------------------------------------------------------------- v1.6 N1: binding-aware bound fidelity
_B_NUM = r"([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)"
_B_UNIT = r"(?:[ \t]*([A-Za-z\u00b0%\u00b5\u03bc][A-Za-z0-9_/^*.\-]{0,14}))?"
_B_SYM = r"(?<![A-Za-z0-9_.])([A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)*)"
_B_OPEN, _B_CLOSE = r"[\[(]", r"[\])]"
_BOUND_INTERVAL_RE = re.compile(
    _B_SYM + r"\s+in\s+" + _B_OPEN + r"\s*" + _B_NUM + _B_UNIT + r"\s*[,;]\s*" + _B_NUM + _B_UNIT + r"\s*" + _B_CLOSE + _B_UNIT)
_BOUND_BETWEEN_RE = re.compile(
    _B_SYM + r"\s+(?:between|from)\s+" + _B_NUM + _B_UNIT + r"\s+(?:and|to)\s+" + _B_NUM + _B_UNIT)
_BOUND_CHAIN_RE = re.compile(
    _B_NUM + _B_UNIT + r"\s*<=?\s*" + _B_SYM + r"\s*<=?\s*" + _B_NUM + _B_UNIT)
_LATEX_REL = (("\\leqslant", "<="), ("\\leq", "<="), ("\\le", "<="), ("\u2264", "<="),
              ("\\in", " in "), ("\u2208", " in "), ("\\left", ""), ("\\right", ""))


def _normalize_bound_text(text: str) -> str:
    """Flatten LaTeX/Unicode relation syntax and `L_{ch}` subscripts so the bound scan sees plain `L_ch in [a, b] m`."""
    text = _normalize_text_units(_normalize_scientific_notation(text))
    for src, dst in _LATEX_REL:
        text = re.sub(re.escape(src) + r"(?![A-Za-z])", dst, text)
    text = re.sub(r"_\{([A-Za-z0-9_,]+)\}", lambda m: "_" + m.group(1).replace(",", "_"), text)
    text = re.sub(r"\\(?:text|mathrm|textrm|rm)\s*\{\s*([^{}]*?)\s*\}", r" \1 ", text)
    text = re.sub(r"\\[ ,;:!]|~|\$", " ", text)
    return text


def _canon(name: str) -> str:
    return re.sub(r"[_\s]", "", name).lower()


def _bound_equal(goal_val: float, goal_unit: str | None, dv_val: float, dv_unit: str) -> bool:
    """A stated endpoint equals the locked endpoint: in the variable's own unit, or after SI conversion of the stated unit."""
    def close(a: float, b: float) -> bool:
        return abs(a - b) <= 2e-3 * max(abs(a), abs(b), 1e-300) or abs(a - b) <= 1e-12

    dv_scale = _unit_factor(dv_unit) or 1.0
    g_scale = _unit_factor(goal_unit) if goal_unit else None
    if g_scale not in (None, 0.0):
        return close(goal_val * g_scale, dv_val * dv_scale)
    return close(goal_val, dv_val) or close(goal_val, dv_val * dv_scale)


def check_variable_bound_fidelity(draft: Any, goal_text: str) -> list[str]:
    """N1 (v1.6): an interval the goal states for a design variable must be the interval the lock binds to THAT variable.

    `check_numeric_fidelity` only proves every goal number survives somewhere in the draft, so `L in [1.0, 3.0] m` could be
    locked as `L in [0.6, 2.8]` while 1.0 and 3.0 survive as other constants. Explicit clauses (`X in [a, b]`, `X \\in [a, b]`,
    `X between a and b`, `a <= X <= b`, with unit suffixes written after the numbers or the closing bracket) whose symbol is a
    locked design variable (exact name, else a unique case/underscore-insensitive name) are compared endpoint by endpoint after
    SI conversion. Clauses about any other symbol are not this gate's business."""
    dvs = list(getattr(draft, "design_variables", ()) or ())
    if not dvs:
        return []
    exact = {d.name: d for d in dvs}
    by_canon: dict[str, list[Any]] = {}
    for d in dvs:
        by_canon.setdefault(_canon(d.name), []).append(d)

    def resolve(sym: str) -> Any | None:
        if sym in exact:
            return exact[sym]
        cands = by_canon.get(_canon(sym), [])
        return cands[0] if len(cands) == 1 else None

    text = "\n".join(re.sub(r"^\s*\(?\d+[.)]\s", "", ln) for ln in normalize_thousands(goal_text).splitlines())
    text = _normalize_bound_text(text)
    clauses: list[tuple[str, float, str | None, float, str | None]] = []
    for m in _BOUND_INTERVAL_RE.finditer(text):
        sym, a, ua, b, ub, uc = m.groups()
        clauses.append((sym, float(a), ua or uc, float(b), ub or uc))
    for m in _BOUND_BETWEEN_RE.finditer(text):
        sym, a, ua, b, ub = m.groups()
        clauses.append((sym, float(a), ua or ub, float(b), ub or ua))
    for m in _BOUND_CHAIN_RE.finditer(text):
        a, ua, sym, b, ub = m.groups()
        clauses.append((sym, float(a), ua or ub, float(b), ub or ua))
    problems: list[str] = []
    for sym, a, ua, b, ub in clauses:
        d = resolve(sym)
        if d is None:
            continue
        lo_goal, hi_goal = (a, b) if a <= b else (b, a)
        lo_unit, hi_unit = (ua, ub) if a <= b else (ub, ua)
        if not (_bound_equal(lo_goal, lo_unit, float(d.lo), d.unit_expr) and _bound_equal(hi_goal, hi_unit, float(d.hi), d.unit_expr)):
            unit_txt = f" {ub or ua}" if (ub or ua) and _unit_factor(ub or ua) is not None else ""
            problems.append(f"{d.name} in [{a:g}, {b:g}]{unit_txt} (the lock binds {d.name} in [{d.lo:g}, {d.hi:g}] {d.unit_expr})")
    return list(dict.fromkeys(problems))


def _check_metric_definition_consistency(draft: Any) -> None:
    """A metric defined both by a governing equality and an objective/constraint definition must use the same law.

    Substituting a downstream algebraic consequence into `definition_expr` changes the locked interface: the model can then
    look infeasible before any classical component exists, bypassing AUTO_FRONTIER escalation. Exact canonical comparison is
    deliberate; algebraic rearrangements belong in the governing-equation set, not in a second contradictory definition.
    """
    from ..composition.rhs_expr import canonical_expr_key, rhs_ast

    def bare_symbol(text: str) -> str | None:
        m = _BARE_SYMBOL_RE.fullmatch(text or "")
        return m.group(1) if m else None

    governing: dict[str, list[tuple[str, str]]] = {}
    for eq in (getattr(draft, "governing_equations", ()) or ()):
        lhs = bare_symbol(eq.lhs_expr)
        if lhs:
            try:
                item = (canonical_expr_key(rhs_ast(eq.rhs_expr)), eq.rhs_expr)
            except Exception:       # reported by validate_symbolic_constraints; it must leave no empty entry behind
                continue
            governing.setdefault(lhs, []).append(item)

    def check(kind: str, ident: str, metric_port: str, definition: str | None) -> None:
        if not definition:
            return
        metric = str(metric_port).rsplit(".", 1)[-1]
        if metric not in governing:
            return
        try:
            key = canonical_expr_key(rhs_ast(definition))
        except Exception:
            return  # parse/operator defects are reported by validate_symbolic_constraints
        if key not in {item[0] for item in governing[metric]}:
            expected = governing[metric][0][1]
            raise ConfigError(
                "TASK_DEFINITION_GOVERNING_MISMATCH",
                f"{kind} {ident}: definition_expr for {metric} is {definition!r}, but the locked governing equality defines "
                f"it as {expected!r}. Use the governing right-hand side exactly (up to commutative ordering) or "
                "omit definition_expr; do not substitute an algebraic consequence into the metric interface")

    for o in draft.objectives:
        check("objective", o.objective_id, o.metric_port, getattr(o, "definition_expr", None))
    for k in draft.constraints:
        check("constraint", k.constraint_id, k.metric_port, getattr(k, "definition_expr", None))


def _same_law(a: Any, b: Any, design: Mapping[str, tuple[float, float]], constants: Mapping[str, float]) -> bool:
    """Do two expression ASTs agree at random points of the declared box? Any unevaluable point answers no."""
    from ..composition.rhs_expr import eval_rhs_ast
    from ..composition.system_ir import expr_free_symbols, expr_of

    draw = random.Random(0)   # seeded: the lock must not depend on the run
    names = sorted(set(expr_free_symbols(expr_of(a))) | set(expr_free_symbols(expr_of(b))))
    for _ in range(48):
        env = {"pi": math.pi, "e_euler": math.e}
        for n in names:
            if n in design:
                env[n] = draw.uniform(*design[n])
            elif n in constants:
                env[n] = constants[n]
            elif n not in env:
                env[n] = draw.uniform(0.5, 2.0)
        try:
            x, y = eval_rhs_ast(a, env), eval_rhs_ast(b, env)
        except (ArithmeticError, ValueError, KeyError):
            return False
        if not (math.isfinite(x) and math.isfinite(y) and math.isclose(x, y, rel_tol=1e-9)):
            return False
    return True


def drop_redundant_definitions(draft: Any) -> tuple[Any, list[str]]:
    """Omit a `definition_expr` that only substitutes other locked governing equations into the law of its metric.

    Such a second copy states nothing new, yet `_check_metric_definition_consistency` rejects it because it changes the
    metric's interface. Dropping it leaves the governing equality as the one law. A definition that computes something
    else is kept, so that check still rejects it."""
    from ..composition.rhs_expr import canonical_expr_key, rhs_ast

    design = {d.name: (float(d.lo), float(d.hi)) for d in draft.design_variables}
    constants = {c.name: float(c.value) for c in draft.global_constants}
    governing: dict[str, list[Any]] = {}
    for eq in draft.governing_equations or ():
        m = _BARE_SYMBOL_RE.fullmatch(eq.lhs_expr or "")
        if m:
            try:
                law = rhs_ast(eq.rhs_expr)
            except Exception:
                continue
            governing.setdefault(m.group(1), []).append(law)

    def inline(node: Any, seen: frozenset[str]) -> Any:
        if isinstance(node, list):
            return [inline(v, seen) for v in node]
        if not isinstance(node, dict):
            return node
        name = node.get("name")
        if node.get("kind") == "sym" and name in governing and name not in seen and name not in design | constants.keys():
            return inline(governing[name][0], seen | {name})
        return {k: inline(v, seen) for k, v in node.items()}

    notes: list[str] = []

    def clean(item: Any) -> Any:
        definition = getattr(item, "definition_expr", None)
        metric = str(item.metric_port).rsplit(".", 1)[-1]
        if not definition or metric not in governing:
            return item
        try:
            own = rhs_ast(definition)
            if canonical_expr_key(own) in {canonical_expr_key(g) for g in governing[metric]}:
                return item
            here = frozenset({metric})
            if not any(_same_law(inline(own, here), inline(g, here), design, constants) for g in governing[metric]):
                return item
        except Exception:
            return item   # unreadable: left to the parse and consistency checks
        notes.append(f"{metric}: omitted definition_expr {definition!r}, the governing equations already compute it")
        return item.model_copy(update={"definition_expr": None})

    objectives = tuple(clean(o) for o in draft.objectives)
    constraints = tuple(clean(k) for k in draft.constraints)
    if not notes:
        return draft, []
    return draft.model_copy(update={"objectives": objectives, "constraints": constraints}), notes


def _check_constraint_direction_language(draft: Any) -> None:
    """Fail closed when a constraint's own generated name/description contradicts its comparator.

    This does not infer physics from prose: it only catches internal direction inversions such as a self-described
    ceiling locked as `>=`, which would silently invert the user's hard constraint.
    """
    upper_cues = ("ceiling", "must not exceed", "not exceed", "at most", "maximum", "upper bound", "no more than")
    lower_cues = ("must be at least", "at least", "minimum", "lower bound", "no less than")
    for k in draft.constraints:
        text = f"{k.constraint_id} {k.description}".lower()
        if k.comparator in (">=", ">") and any(c in text for c in upper_cues):
            raise ConfigError("TASK_CONSTRAINT_DIRECTION_INCONSISTENT",
                              f"{k.constraint_id}: ceiling/upper-bound language conflicts with comparator {k.comparator}")
        if k.comparator in ("<=", "<") and any(c in text for c in lower_cues):
            raise ConfigError("TASK_CONSTRAINT_DIRECTION_INCONSISTENT",
                              f"{k.constraint_id}: floor/lower-bound language conflicts with comparator {k.comparator}")


def pair_user_equalities(draft: Any, goal_text: str) -> Any:
    """`metric = value` in the user's words is two limits. A drafted one-sided `>=` or `<=` would silently weaken it, so the
    missing side is added (the schema has no equality comparator)."""
    text = normalize_thousands(goal_text or "")
    constraints = list(draft.constraints)
    added = []
    for k in constraints:
        if k.threshold is None:
            continue
        metric = str(k.metric_port).rsplit(".", 1)[-1]
        stated = re.finditer(rf"(?<![\w.]){re.escape(metric)}\s*={{1,2}}\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)", text)
        if not any(math.isclose(float(m.group(1)), float(k.threshold), rel_tol=1e-9, abs_tol=0.0) for m in stated):
            continue
        upper = k.comparator.startswith("<")
        opposite = ">=" if upper else "<="
        if any(str(o.metric_port).rsplit(".", 1)[-1] == metric and o.comparator == opposite
               and o.threshold == k.threshold for o in (*constraints, *added)):
            continue
        added.append(k.model_copy(update={
            "constraint_id": f"{k.constraint_id[:44]}_eq", "comparator": opposite,
            "description": f"other side of the stated equality {metric} = {k.threshold:g}"}))
    if not added:
        return draft
    strict = {"<": "<=", ">": ">="}
    paired = {str(a.metric_port).rsplit(".", 1)[-1] for a in added}
    constraints = [k.model_copy(update={"comparator": strict[k.comparator]})
                   if k.comparator in strict and str(k.metric_port).rsplit(".", 1)[-1] in paired else k for k in constraints]
    return draft.model_copy(update={"constraints": (*constraints, *added)})


# ------------------------------------------------------------------------- constant-only definitions become constants
def _constant_values(spec: Any) -> dict[str, tuple[float, str]]:
    found = getattr(spec, "global_constants", None)
    if isinstance(found, Mapping):
        return {n: (float(v[0]), str(v[1])) for n, v in found.items()}
    return {c.name: (float(c.value), c.unit_expr) for c in (found or getattr(spec, "constants", ()) or ())}


def _evaluate_law(expr: str, name_unit: str, known: Mapping[str, tuple[float, str]]) -> float | None:
    """Value of `expr` over constants only, in `name_unit`; None when it needs anything else (no eval: AST walk)."""
    from hypo_verify.ir.function_registry import BUILTIN_CONSTANTS
    from ..composition.rhs_expr import RhsError, eval_rhs_ast, rhs_ast, rhs_dimension, rhs_symbols, _unit

    try:
        symbols = rhs_symbols(expr)
        if not symbols - {"pi"} <= set(known):
            return None
        units = {n: _unit(known[n][1]) for n in symbols if n in known}
        if "pi" in symbols:
            units["pi"] = _unit("1")
        dim, scale = rhs_dimension(rhs_ast(expr), units)
        want_dim, want_scale = _unit(name_unit)
        value = eval_rhs_ast(rhs_ast(expr), {"pi": math.pi, **{n: v for n, (v, _u) in known.items()}})
        if dim != want_dim or scale != want_scale or not math.isfinite(value):
            return None
    except (RhsError, ValueError, ArithmeticError, KeyError):
        return None
    return float(value)


def constant_only_definitions(spec: Any, given: Mapping[str, tuple[float, str]]) -> dict[str, tuple[float, str]]:
    """`{symbol: (value, unit)}` of every governing equation `symbol = expression` whose expression closes over the
    constants in `given` (and earlier results). Design variables and objective / constraint metrics are never taken."""
    taken = {d.name for d in getattr(spec, "design_variables", ()) or ()}
    taken |= {str(x.metric_port).rsplit(".", 1)[-1]
              for x in (*(getattr(spec, "objectives", ()) or ()), *(getattr(spec, "constraints", ()) or ()))}
    known = dict(given)
    found: dict[str, tuple[float, str]] = {}
    grew = True
    while grew:
        grew = False
        for eq in getattr(spec, "governing_equations", ()) or ():
            for name, expr in ((eq.lhs_expr, eq.rhs_expr), (eq.rhs_expr, eq.lhs_expr)):
                name = name.strip()
                if not _BARE_SYMBOL_RE.fullmatch(name) or name in known or name in taken or name == "pi":
                    continue
                value = _evaluate_law(expr, eq.unit_expr, known)
                if value is not None:
                    known[name] = found[name] = (value, eq.unit_expr)
                    grew = True
    return found


def derived_constant_names(spec: Any) -> frozenset[str]:
    """Constants of a lock that are exactly what one of its own constant-only laws evaluates to."""
    constants = _constant_values(spec)
    lhs = {side.strip() for eq in getattr(spec, "governing_equations", ()) or () for side in (eq.lhs_expr, eq.rhs_expr)}
    independent = {n: v for n, v in constants.items() if n not in lhs}
    computed = constant_only_definitions(spec, independent)
    return frozenset(n for n, (v, _u) in computed.items()
                     if n in constants and math.isclose(constants[n][0], v, rel_tol=1e-9))


def draft_to_task_spec(
    draft: Any,
    goal_text: str,
    *,
    physics_profile: str = "STANDARD",
    epistemic_scope: str = "STANDARD_PHYSICS",
    shbt_pack_blake3: str | None = None,
    inherited_names: frozenset[str] = frozenset(),
) -> Any:
    """Deterministically lock a TaskSpecDraft: exact SI signatures via unit algebra, sealed under 0x10."""
    from ..composition.system_ir import lock_task_spec
    from ..schemas.task_spec import DesignVariableSpec, GoverningEquationSpec, ObjectiveSpec, SystemConstraintSpec

    _check_case_uniqueness(draft)
    _check_symbol_length(draft, inherited_names)
    _check_constraint_direction_language(draft)
    _check_metric_definition_consistency(draft)
    draft = _with_quotient_units(pair_user_equalities(draft, goal_text))
    for dv in draft.design_variables:
        if not (math.isfinite(dv.lo) and math.isfinite(dv.hi) and dv.lo < dv.hi):
            raise ConfigError("TASK_DESIGN_BOX_INVALID", f"{dv.name}: [{dv.lo:g}, {dv.hi:g}] is not a range with finite "
                              "bounds and lo < hi; copy the range the goal states")
    gov_eqs = tuple(
        GoverningEquationSpec(
            equation_id=eq.equation_id,
            description=eq.description,
            lhs_expr=eq.lhs_expr.strip(),
            rhs_expr=eq.rhs_expr.strip(),
            unit_expr=eq.unit_expr,
            si_dim_q7=q7(eq.unit_expr),
            rel_tolerance=eq.rel_tolerance,
        )
        for eq in (getattr(draft, "governing_equations", ()) or ())
    )
    task = lock_task_spec(
        task_id=draft.task_id,
        raw_goal_text=goal_text[:4000],
        physical_regime=draft.physical_regime,
        required_subsystems=tuple(draft.required_subsystems),
        global_constants={c.name: (float(c.value), c.unit_expr, q7(c.unit_expr)) for c in draft.global_constants},
        design_variables=tuple(
            DesignVariableSpec(name=d.name, unit_expr=d.unit_expr, si_dim_q7=q7(d.unit_expr), lo=d.lo, hi=d.hi)
            for d in draft.design_variables
        ),
        objectives=tuple(
            ObjectiveSpec(
                objective_id=o.objective_id,
                metric_port=o.metric_port,
                direction=o.direction,
                unit_expr=o.unit_expr,
                target_value=o.target_value,
                hypervolume_ref=o.hypervolume_ref,
                definition_expr=(o.definition_expr.strip() if getattr(o, "definition_expr", None) else None),
            )
            for o in draft.objectives
        ),
        constraints=tuple(
            SystemConstraintSpec(
                constraint_id=k.constraint_id,
                description=k.description,
                metric_port=k.metric_port,
                comparator=k.comparator,
                threshold=k.threshold,
                rhs_expr=(k.rhs_expr.strip() if k.rhs_expr else None),
                definition_expr=(k.definition_expr.strip() if getattr(k, "definition_expr", None) else None),
                unit_expr=k.unit_expr,
                si_dim_q7=q7(k.unit_expr),
            )
            for k in draft.constraints
        ),
        governing_equations=gov_eqs,
        physics_profile=physics_profile,
        epistemic_scope=epistemic_scope,
        shbt_pack_blake3=shbt_pack_blake3,
    )
    validate_symbolic_constraints(task)
    check_symbol_completeness(task)
    check_single_task(task)
    # A quantity fixed by the constants alone (`P_ext = rho_w * g * h`) has nothing to sweep: it is evaluated here and
    # locked as a constant. Its law stays sealed, so the expression, unit and sources remain on record and re-checked.
    derived = constant_only_definitions(task, {n: (v[0], v[1]) for n, v in task.global_constants.items()})
    if derived:
        constants = {**task.global_constants, **{n: (v, u, q7(u)) for n, (v, u) in derived.items()}}
        task = lock_task_spec(**{**{k: getattr(task, k) for k in type(task).model_fields if k != "task_lock_blake3"},
                                 "global_constants": constants})
    return task
