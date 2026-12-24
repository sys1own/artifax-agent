"""User-explicit versus AI-assumed provenance of an auto-completed draft (deterministic, zero LLM).

Auto-fill may recalibrate only what the AI itself assumed. A value counts as user-stated when the user's own words (prompt,
earlier answers, chosen chips) or the locked parent TaskSpec carry it; the planner model's own claim is never enough.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from hypo_verify.ir.units import UnitError, parse_unit

from ..composition.rhs_expr import expanded_expr_key, rhs_ast
from ..schemas.engine_contract import RESERVED_SYMBOLS
from .design_dependence import independent_constraints
from .expression_preflight import (
    canonical_orchestration_rhs_key,
    eval_orchestration_node,
    orchestration_rhs_node,
    orchestration_rhs_symbols,
)
from .lock import normalize_thousands, derived_constant_names
from .box_feasibility import BoxModel, Frozen, build_box_model

__all__ = ["Provenance", "classify_provenance", "lost_user_limits", "missing_user_equations", "user_equations", "moved_user_values", "user_limit_clauses",
           "user_pins", "user_quantities", "user_stated_equation"]

_NUMBER = r"\d+(?:\.\d+)?(?:[eE][+-]?\d+)?"
_UNIT = (r"(?:°\s?[CF]|[A-Za-z%µμ°][A-Za-z0-9_/^*.\-%°]{0,14}"
         r"(?:(?<=[/*])\([A-Za-z0-9_^*.\- ]{1,20}\)[A-Za-z0-9_/^*.\-]{0,14})?)")   # compound denominator: W/(m*K)
_QUANTITY_RE = re.compile(
    rf"(?<![A-Za-z_0-9.$€£])(?P<num>-?{_NUMBER})(?:\s*/\s*(?P<den>{_NUMBER}))?(?:\s*(?P<unit>{_UNIT}))?")
_VALUE = rf"(?P<num>-?{_NUMBER})(?:\s*/\s*(?P<den>{_NUMBER}))?(?![0-9])(?:\s*(?P<unit>{_UNIT}))?"
_HEDGE = r"(?:(?:about|approximately|roughly|around|a|an)\s+|~\s*)?"
_UPPER_WORDS = (
    r"at\s+most|no\s+more\s+than|not\s+more\s+than|(?:not|never)\s+(?:to\s+)?exceed(?:ing)?|without\s+exceeding|below|under|"
    r"less\s+than|limit(?:ed)?\s+(?:of|to)|capped\s+at|cap\s+of|ceiling\s+of|max(?:imum|\.)?(?:\s+[A-Za-z_\-/]+){0,3}?\s+of"
)
_LOWER_WORDS = (
    r"at\s+least|no\s+less\s+than|not\s+less\s+than|more\s+than|greater\s+than|above|(?:must|shall|should)\s+exceed|"
    r"floor\s+of|min(?:imum|\.)?(?:\s+[A-Za-z_\-/]+){0,3}?\s+of"
)
_SYMBOLIC_RE = re.compile(rf"(?<![-=<>!])(?P<op><=|>=|<|>)\s*{_VALUE}")
_VERBAL_UPPER_RE = re.compile(rf"\b(?:{_UPPER_WORDS})\s+{_HEDGE}{_VALUE}", re.I)
_VERBAL_LOWER_RE = re.compile(rf"\b(?:{_LOWER_WORDS})\s+{_HEDGE}{_VALUE}", re.I)
_TRAILING_UPPER_RE = re.compile(rf"(?<![A-Za-z_0-9.$]){_VALUE}\s+(?:or\s+(?:less|lower|below)|max(?:imum)?\b)", re.I)
_TRAILING_LOWER_RE = re.compile(rf"(?<![A-Za-z_0-9.$]){_VALUE}\s+(?:or\s+(?:more|greater|higher|above)|min(?:imum)?\b)", re.I)
_CHAIN_HEAD_RE = re.compile(rf"{_NUMBER}\s*(?:[A-Za-z°µμ%][A-Za-z0-9_/^*.\-]{{0,14}}\s*)?<=?\s*[A-Za-z_][A-Za-z0-9_{{}}]*\s*$")
_NEGATION_RE = re.compile(r"\b(?:not|never|no)\s+$", re.I)
_RELAX_RE = re.compile(
    r"\b(?:relax\w*|loosen\w*|tighten\w*|remov\w+|drop\w*|chang\w+|rais\w+|increas\w+|decreas\w+|reduc\w+|lower\w*|"
    r"widen\w*|instead|replac\w+|no\s+longer)\b", re.I)


def normalize_statement(text: str) -> str:
    """Flatten thousands separators, scientific and LaTeX/Unicode relation syntax to plain `<=`, `>=`, `2.5e-7`."""
    out = normalize_thousands(text or "")
    out = re.sub(r"(\d)\s*(?:\\times|×|⋅|\*|x)\s*10\s*\^\s*\{?\s*([+-]?\d+)\s*\}?", r"\1e\2", out)
    for src, dst in (("\\leqslant", "<="), ("\\geqslant", ">="), ("\\leq", "<="), ("\\geq", ">="), ("\\le ", "<= "),
                     ("\\ge ", ">= "), ("≤", "<="), ("≥", ">="), ("\\,", " "), ("$$", " ")):
        out = out.replace(src, dst)
    out = re.sub(r"\\(?:text|mathrm|textrm|rm)\s*\{\s*([^{}]*?)\s*\}", r" \1 ", out)
    return re.sub(r"^\s*\(?\d+[.)]\s", "", out, flags=re.M)   # list numbering is not a quantity


@dataclass(frozen=True)
class Quantity:
    raw: float
    unit: str | None
    readings: tuple[tuple[float, tuple[Any, ...] | None], ...]   # (coherent SI value, dimension or None)

    def matches(self, si: float, dim: tuple[Any, ...] | None) -> bool:
        for value, own in self.readings:
            if own is not None and dim is not None and own != dim:
                continue
            if _close(value, si):
                return True
        return False


@dataclass(frozen=True)
class Clause:
    direction: str      # "upper" | "lower"
    quantity: Quantity
    text: str


def _close(a: float, b: float) -> bool:
    return abs(a - b) <= 2e-3 * max(abs(a), abs(b)) or abs(a - b) <= 1e-12


def _parse(unit: str | None) -> Any | None:
    if not unit:
        return None
    try:
        return parse_unit(unit.replace("° ", "°"))
    except (UnitError, ValueError, TypeError, KeyError):
        return None


def _si(value: float, unit: str) -> tuple[float, tuple[Any, ...] | None]:
    parsed = _parse(unit) if str(unit).strip() not in ("", "1") else None
    if parsed is None:
        return value, (None if str(unit).strip() not in ("", "1") else _parse("%").dim)
    try:
        return value * float(parsed.scale) + float(parsed.offset), parsed.dim
    except (TypeError, ValueError):
        return value, parsed.dim


def _quantity(num: str, den: str | None, unit: str | None) -> Quantity | None:
    try:
        value = float(num) / (float(den) if den else 1.0)
    except (ValueError, ZeroDivisionError):
        return None
    token = (unit or "").rstrip(".,;:-/^*") or None
    parsed = _parse(token)
    if parsed is None:
        return Quantity(value, None, ((value, None),))
    readings = [_si(value, token)]  # type: ignore[arg-type]
    if token == "C":                # written for degrees Celsius far more often than for coulomb
        readings.append(_si(value, "°C"))
    return Quantity(value, token, tuple(readings))


def user_quantities(text: str) -> list[Quantity]:
    out = []
    for m in _QUANTITY_RE.finditer(normalize_statement(text)):
        q = _quantity(m.group("num"), m.group("den"), m.group("unit"))
        if q is not None:
            out.append(q)
    return out


def user_limit_clauses(text: str, *, revision: bool = False) -> list[Clause]:
    """Hard limits the user wrote as limits (`<= 1600 K`, `at least 5 kN`). Verbal forms need a physical unit."""
    source = normalize_statement(text)
    found: dict[tuple[str, int], Clause] = {}
    patterns = ((_SYMBOLIC_RE, None), (_VERBAL_UPPER_RE, "upper"), (_VERBAL_LOWER_RE, "lower"),
                (_TRAILING_UPPER_RE, "upper"), (_TRAILING_LOWER_RE, "lower"))
    for pattern, direction in patterns:
        for m in pattern.finditer(source):
            q = _quantity(m.group("num"), m.group("den"), m.group("unit"))
            if q is None or q.raw == 0.0:
                continue
            side = direction or ("upper" if m.group("op").startswith("<") else "lower")
            if direction is None:
                if _CHAIN_HEAD_RE.search(source[:m.start()]):
                    continue        # `a <= X <= b` states a variable interval; the bound-fidelity gate owns it
            else:
                if q.unit is None:
                    continue
                if _NEGATION_RE.search(source[max(0, m.start() - 12):m.start()]) and not m.group(0).lower().startswith(
                        ("not ", "never ")):
                    continue        # "no less than" is not "less than", "no more than" is not "more than"
            if revision and _RELAX_RE.search(source[max(0, m.start() - 60):m.start()]):
                continue
            found.setdefault((side, m.start("num")), Clause(side, q, " ".join(m.group(0).split()).rstrip(".,;:")))
    return [found[key] for key in sorted(found, key=lambda k: k[1])]


@dataclass(frozen=True)
class Provenance:
    constraints: frozenset[str] = frozenset()
    constants: frozenset[str] = frozenset()
    endpoints: frozenset[tuple[str, str]] = frozenset()
    laws: frozenset[str] = frozenset()      # derived symbols whose defining expression the user (or parent) wrote

    @property
    def frozen(self) -> Frozen:
        return Frozen(self.endpoints, self.constants)


def _named_value(text: str, name: str, value: float) -> bool:
    """`name ... value` within a short span: the user tied this number to this identifier."""
    for m in re.finditer(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", text):
        for n in re.finditer(rf"-?{_NUMBER}", text[m.end():m.end() + 60]):
            # a number that is an operand of a formula (the 2 in `2 * pi * R * L + 2`) is not a value given to the name
            before, after = text[:m.end() + n.start()].rstrip()[-1:], text[m.end() + n.end():].lstrip()[:1]
            if (before and before in "+*/^") or (after and after in "*^"):
                continue
            if _close(float(n.group(0)), value):
                return True
    return False


def _squeeze(text: str) -> str:
    return re.sub(r"\s+", "", (text or "").replace("**", "^"))


def _trim_fragment(text: str) -> str:
    """A right-hand side cut out of prose: drop the full stop and any ")" that closes the sentence's own parenthesis."""
    out = text.strip().rstrip(".")
    while out.endswith(")") and out.count(")") > out.count("("):
        out = out[:-1].rstrip().rstrip(".")
    return out


_IDENT_RE = re.compile(r"[A-Za-z_]\w*")
_RENAMED_RE = re.compile(r"^(?P<base>[A-Za-z]+)_var\d*$")


def _as_locked(text: str, names: Iterable[str]) -> str:
    """The user's text under the lock's reserved-symbol rename: a locked `t_var` is the `t` they wrote."""
    for name in sorted(names):
        match = _RENAMED_RE.match(name)
        base = match.group("base") if match else ""
        if base in RESERVED_SYMBOLS and not re.search(rf"(?<![A-Za-z0-9_]){name}(?![A-Za-z0-9_])", text):
            text = re.sub(rf"(?<![A-Za-z0-9_'’]){base}(?![A-Za-z0-9_'’])", name, text)
    return text


def _with_intermediates(text: str) -> str:
    """The text plus every equation of the user's with their OWN intermediate definitions substituted in (a lock inlines
    "A = ..." into the laws that use A). Nothing but the user's definitions is substituted."""
    equations = user_equations(text)
    definitions: dict[str, str] = {}
    for lhs, rhs in equations:
        if lhs not in orchestration_rhs_symbols(rhs):
            definitions.setdefault(lhs, rhs)
    extra = []
    for lhs, rhs in equations:
        expanded = rhs
        for _ in range(len(definitions)):
            grown = _IDENT_RE.sub(lambda m: f"({definitions[m.group(0)]})"
                                  if m.group(0) in definitions and m.group(0) != lhs else m.group(0), expanded)
            if grown == expanded or len(grown) > 4000:
                break
            expanded = grown
        if expanded != rhs:
            extra.append(f"{lhs} = {expanded};")
    return "\n".join([text, *extra])


def _user_relations(text: str) -> list[tuple[str, str, str]]:
    """(metric, "<" or ">", canonical right-hand key) of every inequality the user wrote."""
    found = []
    for match in re.finditer(r"(?<![A-Za-z0-9_])([A-Za-z_]\w*)\s*(<=|>=|<|>)\s*([^=;,\n<>]+)", text):
        words = match.group(3).split()
        for end in range(len(words), 0, -1):
            key = _key(_trim_fragment(" ".join(words[:end])))
            if key is not None:
                found.append((match.group(1), match.group(2)[0], key))
                break
    return found


def _stated_keys(text: str) -> set[str]:
    """Canonical keys of every right-hand side the user wrote after an `=`."""
    stated: set[str] = set()
    for fragment in re.findall(r"=\s*([^=;,\n<>]+)", text):
        words = fragment.strip().rstrip(".").split()
        for end in range(len(words), 0, -1):
            try:
                stated.add(canonical_orchestration_rhs_key(_trim_fragment(" ".join(words[:end]))))
                break
            except ValueError:
                continue
    return stated


def _key(expr: str) -> str | None:
    try:
        return canonical_orchestration_rhs_key(expr)
    except ValueError:
        return None


def user_equations(user_text: str) -> list[tuple[str, str]]:
    """(left-hand name, right-hand expression) of every relation between named quantities the user wrote."""
    text = normalize_statement(user_text or "")
    found: list[tuple[str, str]] = []
    # the right side is looked ahead at, not consumed: "h = 3 W/(m^2*K). Balance Q = ..." also states Q
    for match in re.finditer(r"\b([A-Za-z_]\w*)\s*=(?!=)(?=\s*([^=;,\n<>]+))", text):
        if text[:match.start()].rstrip().endswith(("*", "/", "+", "-", "^")):
            continue                                        # the name is only the tail of a longer left side
        words = match.group(2).strip().rstrip(".").split()
        for end in range(len(words), 0, -1):
            expr = _trim_fragment(" ".join(words[:end]))
            if _key(expr) is None:
                continue
            names = set(orchestration_rhs_symbols(expr)) - {"pi", "e"}
            if names and re.search(r"[*/^+\-(]", expr):
                found.append((match.group(1), expr))
            break
    return list(dict.fromkeys(found))


def missing_user_equations(cand: Any, user_text: str, reserved: Iterable[str] = ()) -> list[str]:
    """Relations the user wrote that the draft no longer carries, as they wrote them."""
    laws = [(str(eq.lhs_expr).strip(), str(eq.rhs_expr)) for eq in cand.governing_equations]
    laws += [(str(item.metric_port).rsplit(".", 1)[-1], item.definition_expr)
             for item in (*cand.objectives, *cand.constraints) if getattr(item, "definition_expr", None)]
    carried = {_key(rhs) for _lhs, rhs in laws} | {_key(lhs) for lhs, _rhs in laws}
    skip = set(reserved)
    missing = []
    for lhs, rhs in user_equations(user_text):
        if lhs in skip or set(orchestration_rhs_symbols(rhs)) & (skip - {"pi", "e"}) or _key(rhs) in carried:
            continue
        if not any(name == lhs and user_stated_equation(name, expr, user_text) for name, expr in laws):
            missing.append(f"{lhs} = {rhs}")
    return missing


def _constant_items(cand: Any) -> list[tuple[str, float]]:
    found = getattr(cand, "constants", None)
    if found is None:
        found = getattr(cand, "global_constants", ()) or ()
    if isinstance(found, Mapping):
        return [(name, float(value[0])) for name, value in found.items()]
    return [(c.name, float(c.value)) for c in found]


def _with_locked_constant_names(text: str, cand: Any) -> str:
    """The user's text under the lock's spelling of their constants: a lock that writes `epsilon` for the `eps = 0.85`
    they gave. Only when the locked name is absent from the text and exactly one other name is assigned that value."""
    constants = _constant_items(cand) if cand is not None else []
    locked = {name for name, _value in constants}
    used = set(_IDENT_RE.findall(text))
    assigned = []
    for match in re.finditer(r"(?<![A-Za-z0-9_])([A-Za-z_]\w*)\s*=\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)(?![\d.]*[*/^])", text):
        assigned.append((match.group(1), float(match.group(2))))
    for name, value in constants:
        if name in used:
            continue
        written = {n for n, v in assigned if n not in locked and _close(v, value)}
        if len(written) == 1:
            text = re.sub(rf"(?<![A-Za-z0-9_]){written.pop()}(?![A-Za-z0-9_])", name, text)
    return text


def _expanded(expr: str) -> str | None:
    try:
        return expanded_expr_key(rhs_ast(expr))
    except ValueError:
        return None


def user_stated_equation(lhs: str, rhs: str, user_text: str, cand: Any = None) -> bool:
    """Did the user write this relation? Each side that carries algebra must appear in their own words."""
    text = _with_locked_constant_names(normalize_statement(user_text or ""), cand)
    text = _as_locked(text, set(_IDENT_RE.findall(f"{lhs} {rhs}")))
    squeezed = _squeeze(text)
    sides = [s.strip() for s in (lhs, rhs) if re.search(r"[*/^+\-(]", _squeeze(s))]
    if not sides:
        return False
    expanded = _with_intermediates(text)
    keys = _stated_keys(expanded)

    def written(side: str) -> bool:
        if _squeeze(side) in squeezed:
            return True
        try:
            if canonical_orchestration_rhs_key(side) in keys:
                return True
        except ValueError:
            return False
        mine = _expanded(side)
        return mine is not None and mine in {_expanded(right) for _left, right in user_equations(expanded)}

    return all(written(side) for side in sides)


def _user_laws(text: str, model: BoxModel) -> set[str]:
    squeezed = re.sub(r"\s+", "", text)
    stated = _stated_keys(text)
    out = set()
    for symbol, (expr, _node) in model.definitions.items():
        compact = re.sub(r"\s+", "", expr)
        try:
            key = canonical_orchestration_rhs_key(expr)
        except ValueError:
            continue
        if key in stated or (re.search(r"[*/^+\-]", compact) and compact in squeezed):
            out.add(symbol)
    return out


def _parent_items(parent: Mapping[str, Any] | None, key: str) -> Iterable[Mapping[str, Any]]:
    return (parent or {}).get(key) or ()


def _same_rhs(parent_rhs: Any, con: Any) -> bool:
    if con.rhs_expr:
        return str(parent_rhs).replace(" ", "") == con.rhs_expr.replace(" ", "")
    try:
        return con.threshold is not None and _close(float(parent_rhs), float(con.threshold))
    except (TypeError, ValueError):
        return False


def _fixed_rhs(model: BoxModel, expr: str) -> tuple[float | None, set[str]]:
    """(value, dependencies) of a right-hand side no design variable moves; value None when it does or is undefined."""
    try:
        names = model.dependencies(orchestration_rhs_symbols(expr))
        if names & {v.name for v in model.variables}:
            return None, names
        value = eval_orchestration_node(orchestration_rhs_node(expr), model.env([v.lo for v in model.variables]))
    except (ValueError, ArithmeticError):
        return None, set()
    return (value if math.isfinite(value) else None), names


def classify_provenance(cand: Any, user_text: str, parent: Mapping[str, Any] | None = None) -> Provenance:
    model = build_box_model(cand)
    names = {v.name for v in model.variables} | set(model.constants) | set(model.definitions)
    for expr, _node in model.definitions.values():
        names |= set(_IDENT_RE.findall(expr))
    text = _as_locked(_with_locked_constant_names(normalize_statement(user_text), cand), names)
    quantities = user_quantities(user_text)
    with_units = [q for q in quantities if q.unit is not None]
    specific = [q for q in quantities if q.unit is None and (q.raw != int(q.raw) or abs(q.raw) >= 100)]
    clauses = user_limit_clauses(user_text)
    tagged = {str(t).strip() for t in getattr(cand, "user_mandated", ()) or ()}
    # a value the parent's AI assumed stays an assumption: locking it once did not make it the user's
    assumed: Mapping[str, Any] = (parent or {}).get("assumed") or {}

    def stated(si: float, dim: Any) -> bool:
        return any(q.matches(si, dim) for q in (*with_units, *specific))

    constants: set[str] = set(derived_constant_names(cand))  # computed by a law, which is classified on its own
    for c in getattr(cand, "constants", None) or getattr(cand, "global_constants", ()):
        si, dim = _si(float(c.value), c.unit_expr)
        if (stated(si, dim) or _named_value(text, c.name, float(c.value))
                or (c.name in tagged and any(_close(q.raw, float(c.value)) for q in quantities))
                or (c.name not in assumed.get("constants", ())
                    and any(p.get("name") == c.name and _close(float(p.get("value", math.nan)), float(c.value))
                            for p in _parent_items(parent, "constants")))):
            constants.add(c.name)

    endpoints: set[tuple[str, str]] = set()
    for dv in cand.design_variables:
        for end, value in (("lo", float(dv.lo)), ("hi", float(dv.hi))):
            si, dim = _si(value, dv.unit_expr)
            if (any(q.matches(si, dim) for q in with_units) or _named_value(text, dv.name, value)
                    or (dv.name in tagged and any(_close(q.raw, value) for q in quantities))
                    or (f"{dv.name}.{end}" not in assumed.get("bounds", ())
                        and any(p.get("name") == dv.name and _close(float(p.get(end, math.nan)), value)
                                for p in _parent_items(parent, "design_variables")))):
                endpoints.add((dv.name, end))

    constraints: set[str] = set()
    for con in cand.constraints:
        metric = str(con.metric_port).rsplit(".", 1)[-1]
        if any(str(p.get("metric", "")).rsplit(".", 1)[-1] == metric and p.get("cmp") == con.comparator
               and _same_rhs(p.get("rhs"), con) and p.get("id") not in assumed.get("constraints", ())
               for p in _parent_items(parent, "constraints")):
            constraints.add(con.constraint_id)
            continue
        side = "upper" if con.comparator.startswith("<") else "lower"
        if con.rhs_expr:
            value, names = _fixed_rhs(model, con.rhs_expr)
            used = names & set(model.constants)
            if value is None:
                continue
            if used and used <= constants:
                constraints.add(con.constraint_id)
                continue
        elif con.threshold is not None:
            value = float(con.threshold)
        else:
            continue
        si, dim = _si(value, con.unit_expr)
        if stated(si, dim) or any(c.direction == side and c.quantity.matches(si, dim) for c in clauses):
            constraints.add(con.constraint_id)

    expanded = _with_intermediates(text)
    laws = _user_laws(expanded, model)
    # A number the user wrote inside a relation ("P >= 2.0 * P_ext") may be locked as a named dimensionless constant: the
    # relation is theirs exactly when writing the number back gives the canonical relation they wrote
    literals = {c.name: f"{float(c.value):.15g}" for c in _constants_of(cand)
                if c.name not in constants and str(c.unit_expr).strip() in ("", "1") and float(c.value) >= 0}

    def literalised(expr: str) -> str:
        return _IDENT_RE.sub(lambda m: literals.get(m.group(0), m.group(0)), expr)

    for con in cand.constraints:
        if con.constraint_id in constraints or not con.rhs_expr:
            continue
        metric = str(con.metric_port).rsplit(".", 1)[-1]
        if (metric, con.comparator[0], _key(literalised(con.rhs_expr))) in _user_relations(expanded):
            constraints.add(con.constraint_id)
            constants |= set(_IDENT_RE.findall(con.rhs_expr)) & set(literals)
    written = {(lhs, _key(rhs)) for lhs, rhs in user_equations(expanded)}
    for symbol, (expr, _node) in model.definitions.items():
        if symbol not in laws and literalised(expr) != expr and (symbol, _key(literalised(expr))) in written:
            laws.add(symbol)
            constants |= set(_IDENT_RE.findall(expr)) & set(literals)
    for eq in _parent_items(parent, "governing_equations"):
        symbol = str(eq.get("lhs", "")).strip()
        if (symbol in model.definitions and symbol not in assumed.get("laws", ())
                and str(eq.get("rhs", "")).replace(" ", "") == model.definitions[symbol][0].replace(" ", "")):
            laws.add(symbol)
    for item in (*_parent_items(parent, "objectives"), *_parent_items(parent, "constraints")):
        symbol = str(item.get("metric", "")).rsplit(".", 1)[-1]
        if (symbol in model.definitions and symbol not in assumed.get("laws", ()) and item.get("definition_expr")
                and str(item["definition_expr"]).replace(" ", "") == model.definitions[symbol][0].replace(" ", "")):
            laws.add(symbol)
    return Provenance(frozenset(constraints), frozenset(constants), frozenset(endpoints), frozenset(laws))


def _constants_of(cand: Any) -> Iterable[Any]:
    found = getattr(cand, "constants", None)
    return found if found is not None else getattr(cand, "global_constants", ())


def user_pins(cand: Any, user_text: str, parent: Mapping[str, Any] | None = None,
              *, strict: bool = False) -> list[tuple[str, str, float]]:
    """(kind, name, SI value) of constants and interval ends a later repair of this draft must not move.

    `strict` pins any value whose number the user wrote at all, for drafts that translate the user's own specification."""
    prov = classify_provenance(cand, user_text, parent)
    quantities = user_quantities(user_text)
    limits = [clause.quantity for clause in user_limit_clauses(user_text)]

    def pin(value: float, unit: str, stated: bool) -> float | None:
        si, dim = _si(value, unit)
        if strict:
            return si if stated or any(q.matches(si, dim) or _close(q.raw, value) for q in quantities) else None
        # a number that is also a limit belongs to the limit guard; an assumed value may merely coincide with it
        return si if stated and not any(q.matches(si, dim) for q in limits) else None

    pins = []
    for c in _constants_of(cand):
        si = pin(float(c.value), c.unit_expr, c.name in prov.constants)
        if si is not None:
            pins.append(("constant", c.name, si))
    for dv in cand.design_variables:
        for end, value in (("lo", float(dv.lo)), ("hi", float(dv.hi))):
            si = pin(value, dv.unit_expr, (dv.name, end) in prov.endpoints)
            if si is not None:
                pins.append((end, dv.name, si))
    return pins


def moved_user_values(pins: list[tuple[str, str, float]], cand: Any) -> list[str]:
    """The pinned values this draft no longer carries (a renamed symbol keeps its value and is not reported)."""
    constants = {c.name: _si(float(c.value), c.unit_expr)[0] for c in _constants_of(cand)}
    ends = {(dv.name, end): _si(float(value), dv.unit_expr)[0]
            for dv in cand.design_variables for end, value in (("lo", dv.lo), ("hi", dv.hi))}
    everywhere = [*constants.values(), *ends.values()]
    moved = []
    for kind, name, si in pins:
        own = constants.get(name) if kind == "constant" else ends.get((name, kind))
        if not (_close(own, si) if own is not None else any(_close(value, si) for value in everywhere)):
            moved.append(f"{name}{'' if kind == 'constant' else ' ' + kind} = {si:g}")
    return moved


def lost_user_limits(cand: Any, user_text: str, parent: Mapping[str, Any] | None = None,
                     *, revision: bool = False, follow_up: str = "", require_dependence: bool = True,
                     targeted: set[str] | None = None) -> list[str]:
    """User-stated limits (and locked parent constraints) that no longer appear as hard limits in the draft.

    A limit counts only through a constraint some design variable moves (`require_dependence`): a limit "applied" to a
    constant is not enforced. `targeted` names the parent constraints a follow-up asked to change."""
    model = build_box_model(cand)
    lost: list[str] = []
    vacuous = {c.constraint_id for c in independent_constraints(cand)} if require_dependence else set()
    in_constraints: set[str] = set()
    for con in model.constraints:
        if con.cid not in vacuous:
            in_constraints |= model.constraint_symbols(con)

    for clause in user_limit_clauses(user_text, revision=revision):
        upper = clause.direction == "upper"
        kept = False
        for con in cand.constraints:
            if con.comparator.startswith("<") != upper or con.constraint_id in vacuous:
                continue
            value = _fixed_rhs(model, con.rhs_expr)[0] if con.rhs_expr else con.threshold
            if value is not None and clause.quantity.matches(*_si(float(value), con.unit_expr)):
                kept = True
                break
        if not kept:   # a limit on an input is a design-variable bound
            kept = any(clause.quantity.matches(*_si(v.hi if upper else v.lo, v.unit)) for v in model.variables)
        if not kept:   # or a constant / literal inside the algebra a constraint is computed from
            kept = any(clause.quantity.matches(*_si(model.constants[name], model.units.get(name, "")))
                       for name in in_constraints & set(model.constants))
        if not kept:
            kept = any(clause.quantity.matches(float(n), None)
                       for name in in_constraints if name in model.definitions
                       for n in re.findall(rf"(?<![A-Za-z_0-9.]){_NUMBER}", model.definitions[name][0]))
        if not kept:
            lost.append(f"'{clause.text}'")

    if parent and (targeted is not None or not _RELAX_RE.search(follow_up or "")):
        carried = ({str(c.metric_port).rsplit(".", 1)[-1] for c in (*cand.objectives, *cand.constraints)}
                   | set(model.definitions) | {v.name for v in model.variables})
        for p in _parent_items(parent, "constraints"):
            if targeted and p.get("id") in targeted:
                continue
            metric = str(p.get("metric", "")).rsplit(".", 1)[-1]
            side = str(p.get("cmp", ""))[:1]
            # a metric the follow-up repurposed away is gone on purpose; one still modelled keeps its locked limit
            if metric in carried and not any(
                    str(c.metric_port).rsplit(".", 1)[-1] == metric and c.comparator.startswith(side)
                    and _same_rhs(p.get("rhs"), c) for c in cand.constraints):
                lost.append(f"locked parent constraint {p.get('id')}: {metric} {p.get('cmp')} {p.get('rhs')} "
                            f"{p.get('unit') or ''}".strip())
    return list(dict.fromkeys(lost))
