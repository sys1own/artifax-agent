"""Sound, deterministic repair of Mode B sweep forms before verification (Layer 4, zero LLM, pure).

Every function returns a new target form (or a number) and leaves the physics alone. The verifier still certifies or
refuses the result: nothing here admits anything.

* (`form_projection.sanitize_reserved_identifiers` first: `pi` / `e` are built-in constants, never declared quantities;)
* `canonical_source_quote`          the Mode B prompt is rendered from the form itself, so it can not state a number, range
                                    or comparison the form does not (no model prose reaches the fidelity checks);
* `snap_input_boxes`                an input fed by a certified upstream output sweeps that output's reachable range;
* `repair_claim_bound`              a box-wide bound of a CONSTRUCTIVE law that is false at a probe point (or written with
                                    more digits than the verifier's canonical form can hold) becomes an enclosing interval
                                    bound. A bound equal to a locked requirement is the user's claim and is never touched;
* `positive_denominator_rewrite`    the verifier gives `exp`, `tanh` and `log` no interval enclosure, so a denominator such
                                    as `1 - C_r*exp(-x)` can not be proven nonzero there. When outward-rounded interval
                                    arithmetic proves `den >= floor > 0` on the whole box, `den` and `max(den, floor)` are
                                    the same function on that box, and the second form carries the proof the verifier needs.
"""
from __future__ import annotations

import json
import math
import re
from decimal import ROUND_CEILING, ROUND_FLOOR, Context, Decimal
from fractions import Fraction
from typing import Any, Callable, Mapping, Sequence

from ..composition.rhs_expr import RhsError, eval_rhs_ast, rhs_ast, rhs_dimension
from ..consistency.gate_l2_domain import BUILTIN_BOXES, refined_reachable_interval
from .form_projection import _form_symbol_units, _probe_points, preflight_form, sanitize_reserved_identifiers

__all__ = ["outward", "formula_enclosure", "canonical_source_quote",
           "with_canonical_quote", "snap_input_boxes", "repair_claim_bound", "positive_denominator_rewrite",
           "normalize_form", "drop_unused_inputs", "preflight_with_rewrite", "locked_thresholds", "render_infix", "CLAIM_MARGIN",
           "loosen_claim_bound"]

SWEEP = "invar.form.sweep.v1"
FIXED_POINT = "invar.form.fixed_point.v1"
CLAIM_MARGIN = 0.25          # headroom of a replaced or derived box-wide bound over the enclosure
MAX_CLAIM_DIGITS = 12        # the verifier's canonical form holds about 15; stay well inside
_BUILTIN_POINT = {"pi": math.pi, "e_euler": math.e}
_DENOMINATOR_CODES = ("nonzero denominator", "DERIVED_DOMAIN_UNBOUNDED", "division crosses zero")


def outward(value: float, *, upper: bool, digits: int = MAX_CLAIM_DIGITS) -> str:
    """`value` as a plain decimal of at most `digits` significant figures, rounded away from the enclosed set."""
    if value == 0.0:
        return "0"
    ctx = Context(prec=digits, rounding=ROUND_CEILING if upper else ROUND_FLOOR)
    text = format(ctx.plus(Decimal.from_float(float(value))), "f")
    return (text.rstrip("0").rstrip(".") if "." in text else text) or "0"


def _number(text: Any) -> float | None:
    try:
        v = float(str(text).strip())
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


# --------------------------------------------------------------------------------------------------- source quote
def canonical_source_quote(form: Mapping[str, Any]) -> str | None:
    """The claim sentence of a sweep / fixed-point form, rendered from its own fields; None for other schemas (their
    quote states the question itself, which the fields do not carry)."""
    version = form.get("schema_version")
    if version not in (SWEEP, FIXED_POINT):
        return None
    units = {str(x.get("name")): str(x.get("unit") or "") for key in ("parameters", "searched", "formulas", "unknowns")
             for x in form.get(key) or () if isinstance(x, Mapping)}
    conditions = [c for c in form.get("conditions") or () if isinstance(c, Mapping)]
    if not conditions:
        return None
    claims = []
    for c in conditions:
        lhs, op, rhs = str(c.get("lhs")), str(c.get("op")), str(c.get("rhs"))
        unit = units.get(lhs) or str(form.get("claim_unit") or "")
        claims.append(f"{lhs} {op} {rhs}" + (f" {unit}" if _number(rhs) is not None and unit else ""))
    ranges = ", ".join(f"{s.get('name')} in [{s.get('low')}, {s.get('high')}] {s.get('unit', '1')}"
                       for s in form.get("searched") or () if isinstance(s, Mapping))
    claim = " and ".join(claims)
    if version == FIXED_POINT:
        states = " and ".join(f"{u.get('name')} in [{u.get('low')}, {u.get('high')}] {u.get('unit', '1')}"
                              for u in form.get("unknowns") or () if isinstance(u, Mapping))
        lead = f"For every {ranges} there is" if ranges else "There is"
        return f"{lead} a stable equilibrium {states} with {claim}"
    extrema = "; ".join(f"{e.get('name')} is the {'maximum' if e.get('mode') == 'global_max' else 'minimum'} of "
                        f"{e.get('of')}" for e in form.get("extrema") or () if isinstance(e, Mapping))
    where = f" where {extrema}" if extrema else ""
    if form.get("quantifier") == "exists_domain":
        return (f"There exists a point with {ranges} such that {claim}{where}" if ranges else f"{claim}{where}")
    return (f"For every {ranges}, {claim}{where}" if ranges else f"{claim}{where}")


def with_canonical_quote(form: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(form)
    quote = canonical_source_quote(out)
    if quote is not None:
        out["source_quote"] = quote
    return out


# -------------------------------------------------------------------------------------------- interval enclosures
def _substitute(node: Any, env: Mapping[str, Any]) -> Any:
    if isinstance(node, dict):
        if node.get("kind") == "sym" and node.get("name") in env:
            return env[node["name"]]
        return {k: _substitute(v, env) for k, v in node.items()}
    if isinstance(node, list):
        return [_substitute(v, env) for v in node]
    return node


def _symbols(node: Any) -> set[str]:
    if isinstance(node, dict):
        if node.get("kind") == "sym":
            return {str(node["name"])}
        return set().union(set(), *(_symbols(v) for v in node.values()))
    if isinstance(node, list):
        return set().union(set(), *(_symbols(v) for v in node))
    return set()


def _composed(form: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, tuple[float, float]]] | None:
    """(formula name -> AST over parameters and searched inputs only, box) of a sweep form."""
    box: dict[str, tuple[float, float]] = {}
    for p in form.get("parameters") or ():
        v = _number(p.get("value"))
        if v is None:
            return None
        box[str(p["name"])] = (math.nextafter(v, -math.inf), math.nextafter(v, math.inf))
    for s in form.get("searched") or ():
        lo, hi = _number(s.get("low")), _number(s.get("high"))
        if lo is None or hi is None or not lo <= hi:
            return None
        box[str(s["name"])] = (lo, hi)
    composed: dict[str, Any] = {}
    for f in form.get("formulas") or ():
        try:
            ast = _substitute(rhs_ast(str(f["expr"])), composed)
        except (RhsError, KeyError):
            return None
        if not _symbols(ast) <= set(box) | set(BUILTIN_BOXES):
            return None
        composed[str(f["name"])] = ast
    return composed, box


def _enclose(ast: Any, box: Mapping[str, tuple[float, float]]) -> tuple[float, float] | None:
    try:
        lo, hi = refined_reachable_interval(ast, box)
    except (ValueError, KeyError, ArithmeticError):
        return None
    return (lo, hi) if math.isfinite(lo) and math.isfinite(hi) and lo <= hi else None


def formula_enclosure(form: Mapping[str, Any], name: str) -> tuple[float, float] | None:
    """Outward-rounded range of formula `name` over the form's searched box, or None when it can not be bounded."""
    built = _composed(form)
    if built is None or name not in built[0]:
        return None
    return _enclose(built[0][name], built[1])


def _sampled(form: Mapping[str, Any], ast: Any) -> list[float]:
    names = sorted(str(s["name"]) for s in form.get("searched") or ())
    base = {**_BUILTIN_POINT, **{str(p["name"]): float(p["value"]) for p in form.get("parameters") or ()}}
    out = []
    for point in _probe_points(form, names):
        try:
            v = eval_rhs_ast(ast, {**base, **point})
        except (ArithmeticError, ValueError, KeyError):
            continue
        if math.isfinite(v):
            out.append(v)
    return out


# ---------------------------------------------------------------------------------------------- input boxes, claim
def snap_input_boxes(form: Mapping[str, Any], ranges: Mapping[str, Sequence[Any]]) -> tuple[dict[str, Any], list[str]]:
    """Give every searched input fed by a certified output (`name -> (lo, hi, unit)`) exactly that reachable range."""
    out: dict[str, Any] = json.loads(json.dumps(dict(form)))
    notes: list[str] = []
    for item in out.get("searched") or ():
        known = ranges.get(str(item.get("name")))
        if not known or str(item.get("unit")) != str(known[2]) or not float(known[0]) < float(known[1]):
            continue
        low, high = outward(float(known[0]), upper=False), outward(float(known[1]), upper=True)
        if (item.get("low"), item.get("high")) != (low, high):
            notes.append(f"{item['name']} box [{item.get('low')}, {item.get('high')}] -> [{low}, {high}]")
            item["low"], item["high"] = low, high
    return out, notes


def locked_thresholds(task: Any) -> dict[str, list[float]]:
    """metric -> the requirement numbers the user locked for it: a claim stating one of these is the user's claim."""
    out: dict[str, list[float]] = {}
    for k in getattr(task, "constraints", ()) or ():
        if k.threshold is not None:
            out.setdefault(str(k.metric_port), []).append(float(k.threshold))
    for o in getattr(task, "objectives", ()) or ():
        if o.target_value is not None:
            out.setdefault(str(o.metric_port), []).append(float(o.target_value))
    return out


def enclosing_bound(lo: float, hi: float, op: str, *, margin: float = CLAIM_MARGIN) -> str | None:
    """A clean bound `op` b that the enclosure [lo, hi] proves on the whole box."""
    if op in ("<=", "<"):
        return outward(hi + margin * abs(hi) + 1e-12, upper=True, digits=6)
    if op in (">=", ">"):
        return outward(lo - margin * abs(lo) - 1e-12, upper=False, digits=6)
    return None


def repair_claim_bound(form: Mapping[str, Any], thresholds: Mapping[str, Sequence[float]], *,
                       force: bool = False) -> tuple[dict[str, Any], list[str]]:
    """Replace a false or fragile single box-wide bound of a constructive sweep claim by an enclosing interval bound.

    Only `forall box: formula <op> number` is touched. `force` is used after the verifier itself falsified the bound."""
    out: dict[str, Any] = json.loads(json.dumps(dict(form)))
    conditions = out.get("conditions") or []
    if (out.get("schema_version") != SWEEP or out.get("quantifier") != "forall_domain" or out.get("extrema")
            or len(conditions) != 1):
        return out, []
    cond = conditions[0]
    name, op, rhs = str(cond.get("lhs")), str(cond.get("op")), str(cond.get("rhs"))
    value = _number(rhs)
    formula = next((f for f in out.get("formulas") or () if f.get("name") == name), None)
    if value is None or formula is None or str(out.get("claim_unit")) != str(formula.get("unit")):
        return out, []
    if any(abs(value - t) <= 1e-9 * max(abs(t), 1.0) for t in thresholds.get(name, ())):
        return out, []
    built = _composed(out)
    if built is None or name not in built[0]:
        return out, []
    sampled = _sampled(out, built[0][name])
    if not sampled:
        return out, []
    false = (op in ("<=", "<") and max(sampled) > value) or (op in (">=", ">") and min(sampled) < value)
    digits = len(re.sub(r"[eE].*$", "", rhs).replace("-", "").replace(".", "").lstrip("0").rstrip("0"))
    if not (force or false or digits > MAX_CLAIM_DIGITS):
        return out, []
    enclosure = _enclose(built[0][name], built[1])
    if enclosure is None:
        return out, []
    bound = enclosing_bound(*enclosure, op)
    if bound is None or bound == rhs:
        return out, []
    cond["rhs"] = bound
    return out, [f"claim {name} {op} {rhs} -> {name} {op} {bound} (interval enclosure over the box)"]


def loosen_claim_bound(form: Mapping[str, Any], thresholds: Mapping[str, Sequence[float]]
                       ) -> tuple[dict[str, Any], list[str]]:
    """For a constructive sweep law the verifier could not decide within its effort cap: claim the plain interval bound.

    The tight bound needs the verifier to split the box, hopeless where a quantity repeats (`tanh(m*h)/(m*h)`); the
    unsplit enclosure is weaker but still true, and is proved at once. Only loosens `forall box: formula <op> number`,
    never a locked threshold; downstream input ranges are computed from the formula, not from this bound."""
    out: dict[str, Any] = json.loads(json.dumps(dict(form)))
    conditions = out.get("conditions") or []
    if (out.get("schema_version") != SWEEP or out.get("quantifier") != "forall_domain" or out.get("extrema")
            or len(conditions) != 1):
        return out, []
    cond = conditions[0]
    name, op, rhs = str(cond.get("lhs")), str(cond.get("op")), str(cond.get("rhs"))
    value, built = _number(rhs), _composed(out)
    if value is None or built is None or name not in built[0]:
        return out, []
    if any(abs(value - t) <= 1e-9 * max(abs(t), 1.0) for t in thresholds.get(name, ())):
        return out, []
    try:
        lo, hi = refined_reachable_interval(built[0][name], built[1], budget=1)   # one evaluation: no splitting
    except (ValueError, KeyError, ArithmeticError):
        return out, []
    if not (math.isfinite(lo) and math.isfinite(hi)):
        return out, []
    bound = enclosing_bound(lo, hi, op)
    if bound is None or not (float(bound) > value if op in ("<=", "<") else float(bound) < value):
        return out, []
    cond["rhs"] = bound
    return out, [f"claim {name} {op} {rhs} -> {name} {op} {bound} (unsplit interval bound, the tight one is undecidable)"]


# ------------------------------------------------------------------------------------------- denominator rewrite
def _decimal_text(value: Fraction) -> str:
    den = value.denominator
    for p in (2, 5):
        while den % p == 0:
            den //= p
    if den != 1:
        return f"({value.numerator}/{value.denominator})"
    text = format(Decimal(value.numerator) / Decimal(value.denominator), "f")
    text = text.rstrip("0").rstrip(".") if "." in text else text
    return f"({text})" if text.startswith("-") else text


def render_infix(node: Mapping[str, Any]) -> str:
    """Plain ASCII infix (decimals kept, `^` for powers) of an invar.expr.v1 arithmetic AST."""
    kind = node["kind"]
    if kind == "const":
        return _decimal_text(Fraction(int(str(node["num"])), int(str(node.get("den", "1")))))
    if kind == "sym":
        return str(node["name"])
    if kind == "unary":
        return f"(-{render_infix(node['arg'])})"
    if kind == "binary":
        op = {"add": "+", "sub": "-", "mul": "*", "div": "/", "pow": "^"}[node["op"]]
        return f"({render_infix(node['lhs'])} {op} {render_infix(node['rhs'])})"
    if kind == "call":
        return f"{node['fn']}({', '.join(render_infix(a) for a in node['args'])})"
    raise RhsError("RHS_UNSUPPORTED_NODE", f"cannot render {kind!r}")


def _needs_proof(node: Any) -> bool:
    """Does a denominator contain a construct whose sign the verifier can not read off its terms?"""
    if isinstance(node, dict):
        if node.get("kind") == "unary" or (node.get("kind") == "binary" and node.get("op") == "sub"):
            return True
        if node.get("kind") == "call" and node.get("fn") not in ("max", "min", "sqrt", "abs"):
            return True
        return any(_needs_proof(v) for v in node.values())
    if isinstance(node, list):
        return any(_needs_proof(v) for v in node)
    return False


def positive_denominator_rewrite(form: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Replace a sign-definite dimensionless denominator `d` by `max(d, floor)` (or `min(d, ceiling)`), where the bound
    is proven over the whole box by outward-rounded interval arithmetic, so both expressions are equal on that box."""
    out: dict[str, Any] = json.loads(json.dumps(dict(form)))
    notes: list[str] = []
    if out.get("schema_version") != SWEEP:
        return out, notes
    built = _composed(out)
    if built is None:
        return out, notes
    composed, box = built
    units = _form_symbol_units(out)

    def constant(text: str) -> dict[str, Any]:
        f = Fraction(Decimal(text))
        return {"kind": "const", "num": str(f.numerator), "den": str(f.denominator)}

    def walk(node: Any) -> Any:
        if isinstance(node, list):
            return [walk(v) for v in node]
        if not isinstance(node, dict):
            return node
        node = {k: walk(v) for k, v in node.items()}
        if node.get("kind") != "binary" or node.get("op") != "div" or not _needs_proof(node.get("rhs")):
            return node
        den = node["rhs"]
        try:
            dim, scale = rhs_dimension(den, units)
        except (RhsError, KeyError):
            return node
        if any(dim) or scale != 1:
            return node    # a floor literal is dimensionless; a dimensional denominator is left as it is
        enclosure = _enclose(_substitute(den, composed), box)
        if enclosure is None:
            return node
        lo, hi = enclosure
        if lo > 0.0:
            fn, limit = "max", outward(lo, upper=False, digits=10)
        elif hi < 0.0:
            fn, limit = "min", outward(hi, upper=True, digits=10)
        else:
            return node
        if float(limit) == 0.0:
            return node
        notes.append(f"denominator {render_infix(den)} is proven to stay {'>=' if fn == 'max' else '<='} {limit} on the box")
        return {**node, "rhs": {"kind": "call", "fn": fn, "args": [den, constant(limit)]}}

    for f in out.get("formulas") or ():
        try:
            ast = rhs_ast(str(f["expr"]))
            before = len(notes)
            new = walk(ast)
            if len(notes) > before:
                f["expr"] = render_infix(new)
        except (RhsError, KeyError, ValueError):
            continue
    return out, notes


_PROSE_KEYS = frozenset({"source_quote", "problem_summary", "reasoning_notes", "note"})


def drop_unused_inputs(form: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Remove declared inputs that no formula, balance, condition or extremum mentions.

    Quantifying over an unused variable says nothing, but the archived claim keeps the symbol and the verifier's
    duplicate check then fails (`KeyError`) for every later claim of the same shape."""
    out: dict[str, Any] = json.loads(json.dumps(dict(form)))
    used: set[str] = set()

    def read(node: Any) -> None:
        if isinstance(node, str):
            used.update(re.findall(r"[A-Za-z_]\w*", node))
        elif isinstance(node, list):
            for v in node:
                read(v)
        elif isinstance(node, dict):
            for k, v in node.items():
                if k not in _PROSE_KEYS:
                    read(v)

    for key, value in out.items():
        if key in _PROSE_KEYS:
            continue
        if key in ("searched", "parameters"):
            read([{k: v for k, v in item.items() if k not in ("name", "unit")} for item in value or ()
                  if isinstance(item, dict)])
        else:
            read(value)
    notes: list[str] = []
    for key in ("searched", "parameters"):
        items = out.get(key) or []
        kept = [x for x in items if not isinstance(x, dict) or x.get("name") in used]
        if len(kept) != len(items) and (kept or key == "parameters"):
            notes += [f"dropped unused input {x.get('name')}" for x in items if x not in kept]
            out[key] = kept
    return (with_canonical_quote(out), notes) if notes else (dict(form), notes)


# ------------------------------------------------------------------------------------------------------- pipeline
def normalize_form(form: Mapping[str, Any], *, constructive: bool,
                   ranges: Mapping[str, Sequence[Any]] | None = None,
                   thresholds: Mapping[str, Sequence[float]] | None = None) -> tuple[dict[str, Any], list[str]]:
    """The zero-token normalisation every model-authored form passes before the dry compile. Snapping and re-bounding
    change what is claimed, so they apply to `constructive` law admissions only."""
    out, notes = sanitize_reserved_identifiers(form)
    if constructive:
        if ranges:
            out, more = snap_input_boxes(out, ranges)
            notes += more
        out, more = repair_claim_bound(out, thresholds or {})
        notes += more
    out, more = drop_unused_inputs(out)
    return with_canonical_quote(out), notes + more


def preflight_with_rewrite(form: Mapping[str, Any], *, target_id: str, constructive: bool,
                           thresholds: Mapping[str, Sequence[float]] | None = None,
                           preflight: Callable[..., Any] = preflight_form,
                           **kwargs: Any) -> tuple[dict[str, Any], Any, list[str]]:
    """`preflight(form, deep=True)` plus the verifier-driven repairs of a constructive sweep law: the proven denominator
    floor, the enclosing interval bound after a falsified one, and the looser unsplit bound when the verifier runs out of
    effort. Returns (form, problem, notes)."""
    current = dict(form)
    notes: list[str] = []
    problem = preflight(current, target_id=target_id, deep=True, **kwargs)
    for _ in range(3):
        if problem is None or not constructive:
            break
        if str(getattr(problem, "code", "")) == "VERIFIED_FALSIFICATION":
            repaired, more = repair_claim_bound(current, thresholds or {}, force=True)
        elif any(marker in str(problem) for marker in _DENOMINATOR_CODES):
            repaired, more = positive_denominator_rewrite(current)
        elif "BUDGET_EXHAUSTED" in str(problem):
            repaired, more = loosen_claim_bound(current, thresholds or {})
        else:
            break
        if not more:
            break
        current = with_canonical_quote(repaired)
        notes += more
        problem = preflight(current, target_id=target_id, deep=True, **kwargs)
    return current, problem, notes
