"""Pre-seal domain well-posedness preflight of an INIT_LOCK draft (Layer 5, zero LLM, pure and deterministic).

The reasoning tier is free to invent auxiliary design variables the goal never bounds (a wall-thickness ratio, a fill
fraction). A closed `[0, 0.5]` box for such a variable can put a pole inside the sealed TaskSpec (zero wall thickness makes the
section modulus of a hollow section 0, so the stress definition divides by 0) or push a strict constraint onto its boundary
(`1 - 2*ratio > 0` collapses at 0.5). Falsum rightly refuses to certify a singular denominator, so the run then burns its whole
budget on a law that can never certify. This module finds those defects BEFORE the lock is sealed (tag 0x10):

* every locked definition (objective / constraint `definition_expr`, bare-symbol governing equation) is inlined down to design
  variables and locked constants and evaluated on a corner-and-midpoint grid of the closed design box (`eval_rhs_ast`: no
  eval/exec/sympify);
* a division whose denominator is exactly 0, cancels to 0 (relative 1e-12 of its own terms) or changes sign on the grid is a
  POLE; a strict `>` / `<` constraint that fails on the grid is a STRICT_BOUNDARY collision;
* a defect is ATTRIBUTABLE only when it vanishes once the endpoints the goal does NOT state are nudged inward. A bound the goal
  states (matched by value, in its own unit or SI) is never touched, never reported as repairable and never moved.

`repair_auxiliary_bounds` is the deterministic fallback after one LLM repair pass: it moves only attributable, un-stated
endpoints inward in 5 % steps of their own span (at most 5 steps) and reports every move.
"""
from __future__ import annotations

import itertools
import math
import random
import re
from dataclasses import dataclass, field
from typing import Any, Mapping

from ..composition.rhs_expr import RhsError, eval_rhs_ast, rhs_ast, rhs_symbols
from ..control.direct_definition import _definitions
from ..control.input_normalizer import normalize_thousands
from ..control.implicit_binding import _inline
from ..schemas.engine_contract import MAX_PROBES, RESERVED_SYMBOLS, swept_long_symbols

__all__ = ["RESERVED_SYMBOLS", "rename_reserved_symbols", "DomainIssue", "DomainReport", "stated_endpoints", "check_domain_wellposedness", "domain_diagnostic",
           "repair_auxiliary_bounds", "MAX_PROBES", "TRIM_STEP", "MAX_TRIM_STEPS"]

TRIM_STEP = 0.05          # fraction of the ORIGINAL span one repair step moves an endpoint inward
MAX_TRIM_STEPS = 5        # so no endpoint ever moves more than 25 % of its span
_NUDGE = 0.02             # probe offset used to test that a defect is caused by an open endpoint
# Names the embedded verifier reads as its own symbols (probed: a `searched`/`parameters` entry named `t`, the time axis, is
# refused with SI_OR_SEMANTIC_MISMATCH, `pi` is the constant). A locked id with one of these names could never certify.
_RENAME_KEYS = frozenset({"name", "metric_port", "definition_expr", "rhs_expr", "lhs_expr"})
_BUILTINS = {"pi": math.pi, "e_euler": math.e}
_NUM_RE = re.compile(r"(?<![A-Za-z_0-9.])(\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)")


@dataclass(frozen=True)
class DomainIssue:
    kind: str                       # "POLE" | "STRICT_BOUNDARY"
    where: str                      # locked entity ("constraint stress_limit definition_expr")
    detail: str                     # what happens, at which point of the box
    endpoints: tuple[tuple[str, str], ...] = ()   # un-stated (variable, "lo"|"hi") endpoints present at the failing points


@dataclass(frozen=True)
class DomainReport:
    issues: tuple[DomainIssue, ...] = ()      # attributable to an endpoint the goal does not state: repairable
    residual: tuple[DomainIssue, ...] = ()    # present even with those endpoints nudged inward: not this gate's to move
    stated: Mapping[str, tuple[bool, bool]] = field(default_factory=dict)


# ----------------------------------------------------------------------------------------------- draft / task adapters
def _dvs(x: Any) -> list[Any]:
    return list(getattr(x, "design_variables", ()) or ())


def _constants(x: Any) -> dict[str, float]:
    gc = getattr(x, "global_constants", None) or ()
    if isinstance(gc, Mapping):
        return {str(n): float(v[0] if isinstance(v, (tuple, list)) else v) for n, v in gc.items()}
    return {str(c.name): float(c.value) for c in gc}


def _unit_scale(unit: str | None) -> float:
    from .lock import _unit_factor

    f = _unit_factor(unit)
    return 1.0 if f in (None, 0.0) else float(f)


def _goal_numbers(goal_text: str) -> list[float]:
    from .lock import _normalize_scientific_notation, _normalize_text_units

    text = "\n".join(re.sub(r"^\s*\(?\d+[.)]\s", "", ln) for ln in normalize_thousands(goal_text or "").splitlines())
    text = _normalize_text_units(_normalize_scientific_notation(text))
    out: list[float] = []
    for m in _NUM_RE.finditer(text):
        try:
            out.append(abs(float(m.group(1))))
        except ValueError:
            continue
    return out


_ONE_SIDED_RE = re.compile(r"(?<![A-Za-z0-9_.])([A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)*)\s*(<=|>=|<|>)\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)")


def _clause_endpoints(dvs: list[Any], goal_text: str) -> dict[str, set[str]]:
    """Endpoints a goal CLAUSE binds to a named variable (`X in [a, b]`, `a <= X <= b`, `X between a and b`, `X >= a`).
    A bare `0` elsewhere in the goal (`R_in = R - t > 0`) states nothing about `t`; a clause that names the variable does,
    including a stated `0`."""
    from .lock import (_BOUND_BETWEEN_RE, _BOUND_CHAIN_RE, _BOUND_INTERVAL_RE, _canon, _normalize_bound_text)

    by_name = {str(d.name): d for d in dvs}
    by_canon: dict[str, list[Any]] = {}
    for d in dvs:
        by_canon.setdefault(_canon(str(d.name)), []).append(d)

    def resolve(sym: str) -> Any | None:
        if sym in by_name:
            return by_name[sym]
        c = by_canon.get(_canon(sym), [])
        return c[0] if len(c) == 1 else None

    text = _normalize_bound_text("\n".join(re.sub(r"^\s*\(?\d+[.)]\s", "", ln) for ln in normalize_thousands(goal_text or "").splitlines()))
    hits: dict[str, set[str]] = {}

    def mark(d: Any, values: list[float], units: list[str | None]) -> None:
        sc = _unit_scale(getattr(d, "unit_expr", None))
        for v, u in zip(values, units):
            g = _unit_scale(u) if u else 1.0
            for side, bound in (("lo", float(d.lo)), ("hi", float(d.hi))):
                for cand in (v, v * g, v / sc if sc else v, v * g / sc if sc else v):
                    if abs(cand - bound) <= 2e-3 * max(abs(cand), abs(bound), 1e-300) or abs(cand - bound) <= 1e-12:
                        hits.setdefault(str(d.name), set()).add(side)

    for m in _BOUND_INTERVAL_RE.finditer(text):
        sym, a, ua, b, ub, uc = m.groups()
        d = resolve(sym)
        if d is not None:
            mark(d, [float(a), float(b)], [ua or uc, ub or uc])
    for m in _BOUND_BETWEEN_RE.finditer(text):
        sym, a, ua, b, ub = m.groups()
        d = resolve(sym)
        if d is not None:
            mark(d, [float(a), float(b)], [ua or ub, ub or ua])
    for m in _BOUND_CHAIN_RE.finditer(text):
        a, ua, sym, b, ub = m.groups()
        d = resolve(sym)
        if d is not None:
            mark(d, [float(a), float(b)], [ua or ub, ub or ua])
    for m in _ONE_SIDED_RE.finditer(text):
        sym, op, v = m.groups()
        d = resolve(sym)
        if d is not None and op in ("<=", ">="):  # a STRICT `t > 0` asks for an open boundary: it does not state a closed one
            mark(d, [float(v)], [None])
    return hits


def stated_endpoints(draft: Any, goal_text: str) -> dict[str, tuple[bool, bool]]:
    """`{variable: (lo_stated, hi_stated)}`: an endpoint is stated when the goal binds it by a clause naming the variable, or
    its non-zero value (or its SI scale) is a number the goal still has to give. Every number the goal writes is a MULTISET
    entry that states ONE bound: clause-bound endpoints consume theirs first, so a value an auxiliary variable merely shares
    with another variable's stated bound (a wall thickness capped at 0.15 next to `R in [0.15, 0.4]`) does not protect it. A
    bare `0` (as in `... > 0`) never counts as a stated bound by itself."""
    pool = [g for g in _goal_numbers(goal_text) if g != 0.0]
    used: dict[int, set[tuple[str, str]]] = {}      # pool index -> {(side, unit)} of the endpoints that consumed it
    dvs = _dvs(draft)
    clause = _clause_endpoints(dvs, goal_text)

    def take(v: float, scale: float, side: str, unit: str, *, clause_bound: bool) -> bool:
        if v == 0.0:
            return False
        cands = (abs(v), abs(v) * scale, abs(v) / scale if scale else abs(v))

        def near(g: float) -> bool:
            return any(abs(c - g) <= 2e-3 * max(c, g, 1e-300) or abs(c - g) <= 1e-12 for c in cands)

        for i, g in enumerate(pool):
            if near(g) and i not in used:
                used[i] = {(side, unit)}
                return True
        if clause_bound:
            return False
        # a written number already spent on another variable's bound may still state a SIBLING bound (the same side of a
        # variable with the same unit: `t_w, t_h in [0, 0.5]`), never the opposite end or another quantity (`R_lo` vs `t_hi`)
        return any(near(g) and (side, unit) in used[i] for i, g in enumerate(pool) if i in used)

    scales = {str(d.name): _unit_scale(getattr(d, "unit_expr", None)) for d in dvs}
    units = {str(d.name): str(getattr(d, "unit_expr", "") or "") for d in dvs}
    for d in dvs:        # clause-bound endpoints use up their own number first
        n = str(d.name)
        for side in clause.get(n, ()):
            take(float(d.lo if side == "lo" else d.hi), scales[n], side, units[n], clause_bound=True)
    out: dict[str, tuple[bool, bool]] = {}
    for d in dvs:
        sc = scales[str(d.name)]
        c = clause.get(str(d.name), set())
        n = str(d.name)
        lo_s = "lo" in c or take(float(d.lo), sc, "lo", units[n], clause_bound=False)
        hi_s = "hi" in c or take(float(d.hi), sc, "hi", units[n], clause_bound=False)
        # one written end of an interval whose other end is 0 states the interval: the 0 is the user's too
        if hi_s and not lo_s and float(d.lo) == 0.0:
            lo_s = True
        if lo_s and not hi_s and float(d.hi) == 0.0:
            hi_s = True
        out[str(d.name)] = (lo_s, hi_s)
    return out


# ---------------------------------------------------------------------------------------------------- probing helpers
class _Item:
    """One resolved expression the probes evaluate: a definition, or the two sides of a strict constraint."""

    def __init__(self, where: str, text: str, ast: dict[str, Any]) -> None:
        self.where, self.text, self.ast = where, text, ast


def _resolve(text: str, defs: Mapping[str, tuple[str, str, str]], keep: set[str], skip: str = "") -> tuple[str, dict[str, Any]] | None:
    other = {s: e for s, (e, _u, _i) in defs.items() if s != skip}
    inlined = _inline(text, other, keep)
    if inlined is None:
        return None
    try:
        syms = rhs_symbols(inlined)
        ast = rhs_ast(inlined)
    except RhsError:
        return None
    if not (syms - set(_BUILTINS)) <= keep:
        return None  # an open metric (no locked definition) cannot be evaluated here: never a false positive
    return inlined, ast


def _collect(task: Any) -> tuple[list[_Item], list[tuple[str, _Item, str, _Item]]]:
    """(expressions whose denominators are probed, strict constraints as (where, value, comparator, threshold))."""
    defs = _definitions(task)
    dvs = {str(d.name) for d in _dvs(task)}
    keep = dvs | set(_constants(task))
    items: list[_Item] = []
    for sym, (expr, _unit, src) in defs.items():
        r = _resolve(expr, defs, keep, skip=sym)
        if r is not None:
            items.append(_Item(f"definition of {sym} ({src})", *r))
    for k in getattr(task, "constraints", ()) or ():
        rhs = getattr(k, "rhs_expr", None)
        if rhs:
            r = _resolve(rhs, defs, keep)
            if r is not None:
                items.append(_Item(f"constraint {k.constraint_id} rhs_expr", *r))
    strict: list[tuple[str, _Item, str, _Item]] = []
    for k in getattr(task, "constraints", ()) or ():
        if k.comparator not in (">", "<"):
            continue
        port = str(k.metric_port).rsplit(".", 1)[-1]
        if port in dvs:
            val = _resolve(port, defs, keep)
        elif port in defs:
            val = _resolve(defs[port][0], defs, keep, skip=port)
        else:
            val = None
        if val is None:
            continue
        if getattr(k, "rhs_expr", None):
            thr = _resolve(k.rhs_expr, defs, keep)
        elif k.threshold is not None:
            thr = _resolve(repr(float(k.threshold)), defs, keep)
        else:
            thr = None
        if thr is None:
            continue
        strict.append((f"constraint {k.constraint_id}: {port} {k.comparator} {getattr(k, 'threshold', None) if k.threshold is not None else k.rhs_expr}",
                       _Item("value", *val), k.comparator, _Item("threshold", *thr)))
    return items, strict


def _denominators(node: Any, acc: list[dict[str, Any]]) -> None:
    if isinstance(node, dict):
        if node.get("kind") == "binary":
            if node.get("op") == "div":
                acc.append(node["rhs"])
            elif node.get("op") == "pow":
                e = node.get("rhs") or {}
                if e.get("kind") == "const" and str(e.get("num", "0")).startswith("-"):
                    acc.append(node["lhs"])
        for v in node.values():
            _denominators(v, acc)
    elif isinstance(node, list):
        for v in node:
            _denominators(v, acc)


def _cancel_scale(node: Any, env: Mapping[str, float]) -> float:
    """Magnitude of the terms of the first additive node of a denominator (`|a| + |b|` of `a - b`), else 0."""
    if not isinstance(node, dict):
        return 0.0
    if node.get("kind") == "binary":
        if node.get("op") in ("add", "sub"):
            a, b = eval_rhs_ast(node["lhs"], env), eval_rhs_ast(node["rhs"], env)
            return abs(a) + abs(b) if math.isfinite(a) and math.isfinite(b) else 0.0
        if node.get("op") in ("mul", "div", "pow"):
            return max(_cancel_scale(node["lhs"], env), _cancel_scale(node["rhs"], env))
    if node.get("kind") == "unary":
        return _cancel_scale(node.get("arg"), env)
    return 0.0


def _axes(dvs: list[Any], bounds: Mapping[str, tuple[float, float]], nudge: set[tuple[str, str]]) -> dict[str, list[float]]:
    out: dict[str, list[float]] = {}
    for d in dvs:
        lo, hi = bounds[str(d.name)]
        span = hi - lo
        lo_p = lo + _NUDGE * span if (str(d.name), "lo") in nudge else lo
        hi_p = hi - _NUDGE * span if (str(d.name), "hi") in nudge else hi
        out[str(d.name)] = [lo_p, 0.5 * (lo + hi), hi_p]
    return out


def _grid(axes: Mapping[str, list[float]]) -> list[dict[str, float]]:
    names = list(axes)
    if 3 ** len(names) <= MAX_PROBES:
        return [dict(zip(names, combo)) for combo in itertools.product(*(axes[n] for n in names))]
    rng = random.Random(0x10)
    pts = [{n: axes[n][i] for n in names} for i in (0, 1, 2)]  # all-low, all-mid, all-high
    while len(pts) < MAX_PROBES:
        pts.append({n: axes[n][rng.randrange(3)] for n in names})
    return pts


def _point_text(point: Mapping[str, float], names: list[str]) -> str:
    return ", ".join(f"{n}={point[n]:.6g}" for n in names)


@dataclass
class _Failure:
    kind: str
    where: str
    detail: str
    points: list[dict[str, float]]
    used: frozenset[str] = frozenset()  # design variables the failing expression actually depends on


def _probe(task: Any, bounds: Mapping[str, tuple[float, float]], nudge: set[tuple[str, str]], names: list[str]) -> list[_Failure]:
    items, strict = _collect(task)
    dvs = _dvs(task)
    consts = {**_BUILTINS, **_constants(task)}
    points = _grid(_axes(dvs, bounds, nudge))
    fails: list[_Failure] = []
    for it in items:
        dens: list[dict[str, Any]] = []
        _denominators(it.ast, dens)
        for dn in dens:
            used = sorted(s for s in rhs_symbols_of(dn) if s in names)
            bad: list[dict[str, float]] = []
            vals: list[float] = []
            for p in points:
                env = {**consts, **p}
                v = eval_rhs_ast(dn, env)
                if not math.isfinite(v):
                    continue  # an inner pole is reported by its own denominator
                vals.append(v)
                scale = _cancel_scale(dn, env)
                if v == 0.0 or (scale > 0.0 and abs(v) <= 1e-12 * scale):
                    bad.append(p)
            if bad:
                p0 = bad[0]
                fails.append(_Failure("POLE", it.where, f"a denominator is 0 at {_point_text(p0, used or names)}", bad,
                                      frozenset(used)))
            elif vals and min(vals) < 0.0 < max(vals):
                fails.append(_Failure("POLE", it.where, "a denominator changes sign inside the box (it crosses 0)",
                                      [p for p, v in zip(points, vals) if abs(v) <= 0.05 * max(abs(x) for x in vals)] or points[:1],
                                      frozenset(used)))
    for where, val, cmp_, thr in strict:
        bad = []
        for p in points:
            env = {**consts, **p}
            a, b = eval_rhs_ast(val.ast, env), eval_rhs_ast(thr.ast, env)
            if not (math.isfinite(a) and math.isfinite(b)):
                continue
            if (cmp_ == ">" and a <= b) or (cmp_ == "<" and a >= b):
                bad.append(p)
        if bad:
            used = sorted({s for s in rhs_symbols_of(val.ast) | rhs_symbols_of(thr.ast) if s in names})
            fails.append(_Failure("STRICT_BOUNDARY", where,
                                  f"the strict inequality fails (is not strictly satisfied) at {_point_text(bad[0], used or names)}", bad,
                                  frozenset(used)))
    return fails


def rhs_symbols_of(ast: Any) -> set[str]:
    if isinstance(ast, dict):
        found = {str(ast["name"])} if ast.get("kind") == "sym" and "name" in ast else set()
        for v in ast.values():
            found |= rhs_symbols_of(v)
        return found
    if isinstance(ast, list):
        return set().union(*(rhs_symbols_of(v) for v in ast)) if ast else set()
    return set()


# --------------------------------------------------------------------------------------------------------- public API
def _open_endpoints(draft: Any, stated: Mapping[str, tuple[bool, bool]]) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for d in _dvs(draft):
        lo_s, hi_s = stated.get(str(d.name), (False, False))
        if not lo_s:
            out.add((str(d.name), "lo"))
        if not hi_s:
            out.add((str(d.name), "hi"))
    return out


def _at_endpoint(point: Mapping[str, float], bounds: Mapping[str, tuple[float, float]], open_eps: set[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
    hit: list[tuple[str, str]] = []
    for name, v in point.items():
        lo, hi = bounds[name]
        if (name, "lo") in open_eps and v == lo:
            hit.append((name, "lo"))
        if (name, "hi") in open_eps and v == hi:
            hit.append((name, "hi"))
    return tuple(sorted(hit))


def check_domain_wellposedness(draft: Any, goal_text: str, *, bounds: Mapping[str, tuple[float, float]] | None = None) -> DomainReport:
    """Probe the draft's closed design box. `bounds` overrides the draft's own bounds (used by the repair loop)."""
    dvs = _dvs(draft)
    if not dvs:
        return DomainReport()
    names = [str(d.name) for d in dvs]
    bnds = dict(bounds) if bounds is not None else {str(d.name): (float(d.lo), float(d.hi)) for d in dvs}
    stated = stated_endpoints(draft, goal_text)
    open_eps = _open_endpoints(draft, stated)
    base = _probe(draft, bnds, set(), names)
    if not base:
        return DomainReport(stated=stated)
    nudged = _probe(draft, bnds, open_eps, names)
    still = {(f.kind, f.where) for f in nudged}
    issues, residual = [], []
    for f in base:
        eps = tuple(sorted({e for p in f.points for e in _at_endpoint(p, bnds, open_eps) if e[0] in f.used}))
        issue = DomainIssue(f.kind, f.where, f.detail, eps)
        (residual if (f.kind, f.where) in still or not eps else issues).append(issue)
    return DomainReport(tuple(issues), tuple(residual), stated)


def repair_auxiliary_bounds(draft: Any, goal_text: str) -> tuple[Any, list[str]]:
    """Move only attributable, un-stated endpoints inward (5 % of their span per step, at most 5 steps). Returns the (possibly
    unchanged) draft and one note per moved endpoint. A stated bound is never changed; when the box cannot be repaired by
    un-stated endpoints alone the draft is returned unchanged with no notes."""
    dvs = _dvs(draft)
    if not dvs:
        return draft, []
    orig = {str(d.name): (float(d.lo), float(d.hi)) for d in dvs}
    cur = dict(orig)
    for _step in range(MAX_TRIM_STEPS):
        rep = check_domain_wellposedness(draft, goal_text, bounds=cur)
        eps = sorted({e for i in rep.issues for e in i.endpoints})
        if not rep.issues or not eps:
            break
        for name, side in eps:
            lo, hi = cur[name]
            span0 = orig[name][1] - orig[name][0]
            cur[name] = (lo + TRIM_STEP * span0, hi) if side == "lo" else (lo, hi - TRIM_STEP * span0)
    if cur == orig or check_domain_wellposedness(draft, goal_text, bounds=cur).issues:
        return draft, []
    notes = [f"{n}: [{orig[n][0]:.6g}, {orig[n][1]:.6g}] -> [{cur[n][0]:.6g}, {cur[n][1]:.6g}] "
             f"(the goal does not state {'this bound' if (cur[n][0] != orig[n][0]) != (cur[n][1] != orig[n][1]) else 'these bounds'}; "
             "the closed box made a denominator or a strict constraint singular)" for n in cur if cur[n] != orig[n]]
    new_dvs = tuple(d.model_copy(update={"lo": cur[str(d.name)][0], "hi": cur[str(d.name)][1]}) if cur[str(d.name)] != orig[str(d.name)] else d
                    for d in dvs)
    return draft.model_copy(update={"design_variables": new_dvs}), notes


def domain_diagnostic(draft: Any, goal_text: str, report: DomainReport) -> str:
    """The exact LOCK_DOMAIN_SINGULAR repair text fed to the INIT_LOCK translation retry."""
    fixed, _ = repair_auxiliary_bounds(draft, goal_text)
    suggest = ""
    if fixed is not draft:
        cur = {str(d.name): d for d in _dvs(draft)}
        moved = [f"{d.name} in [{d.lo:.6g}, {d.hi:.6g}]" for d in _dvs(fixed) if (d.lo, d.hi) != (cur[str(d.name)].lo, cur[str(d.name)].hi)]
        suggest = " For example declare " + ", ".join(moved) + "."
    names = sorted({n for i in report.issues for n, _s in i.endpoints})
    lines = "; ".join(f"{i.where}: {i.detail}" for i in report.issues[:4])
    return (f"LOCK_DOMAIN_SINGULAR: the closed design box contains a singular or boundary-colliding point ({lines}). "
            f"The goal does not state the bounds of {', '.join(names) or 'the auxiliary variable'}: redeclare them with a strictly "
            "positive floor and an upper bound strictly inside every collapse limit so the locked box is well-posed in its "
            f"interior.{suggest} Keep every bound the goal states exactly as written.")


def _fresh(base: str, taken: set[str]) -> str:
    new, i = f"{base}_var", 1
    while new in taken:
        i += 1
        new = f"{base}_var{i}"
    taken.add(new)
    return new


def rename_reserved_symbols(draft: Any) -> tuple[Any, dict[str, str]]:
    """Deterministic, zero-token, semantics-preserving rename of a locked identifier the verifier reserves (`t`, `pi`).

    The name is replaced everywhere an identifier can occur (design variables, constants, metric ports, definition / rhs /
    governing-equation expressions); prose fields are left alone. Returns the (possibly unchanged) draft and `{old: new}`.
    A declared dimensionless constant `pi` that IS pi is dropped instead: every law then uses the exact built-in, not a
    truncated copy of it."""
    data = draft.model_dump(mode="json")
    declared = data.get("global_constants") or []
    builtin = [c for c in declared if c.get("name") == "pi" and str(c.get("unit_expr")) in ("1", "", "dimensionless")
               and abs(float(c.get("value")) - math.pi) <= 5e-5]
    if builtin:
        data["global_constants"] = [c for c in declared if c not in builtin]
    names: set[str] = set()

    def collect(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if k in ("name", "metric_port") and isinstance(v, str):
                    names.add(v)
                else:
                    collect(v)
        elif isinstance(node, list):
            for v in node:
                collect(v)

    collect(data)
    hit = sorted(n for n in names if n in RESERVED_SYMBOLS)
    dropped = {"pi": "the built-in pi"} if builtin else {}
    if not hit:
        return (type(draft).model_validate(data), dropped) if builtin else (draft, {})
    taken = set(names)
    mapping = {n: _fresh(n, taken) for n in hit}

    def sub(text: str) -> str:
        for old, new in mapping.items():
            text = re.sub(rf"(?<![A-Za-z0-9_.]){re.escape(old)}(?![A-Za-z0-9_])", new, text)
        return text

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            return {k: (sub(v) if k in _RENAME_KEYS and isinstance(v, str) else walk(v)) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    return type(draft).model_validate(walk(data)), {**dropped, **mapping}


def shorten_long_symbols(draft: Any, limit: int, stated: str = "") -> tuple[Any, dict[str, str]]:
    """Deterministic, semantics-preserving abbreviation of AI-chosen identifiers longer than `limit`, everywhere an
    identifier can occur. A name the user wrote (in `stated`) is left for the lock to report."""
    data = draft.model_dump(mode="json")
    names: set[str] = set()

    def collect(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if k in ("name", "metric_port") and isinstance(v, str):
                    names.add(v.rsplit(".", 1)[-1])
                elif k == "lhs_expr" and isinstance(v, str) and v.strip().isidentifier():
                    names.add(v.strip())
                else:
                    collect(v)
        elif isinstance(node, list):
            for v in node:
                collect(v)

    collect(data)
    long = sorted(n for n in swept_long_symbols(draft, limit)
                  if not re.search(rf"(?<![A-Za-z0-9_]){re.escape(n)}(?![A-Za-z0-9_])", stated))
    if not long:
        return draft, {}
    taken = {n.lower() for n in names}
    mapping: dict[str, str] = {}
    for name in long:
        parts = [p for p in name.split("_") if p]
        short = "_".join(p[:4] for p in parts)[:limit].rstrip("_") or name[:limit]
        new, i = short, 1
        while new.lower() in taken:
            i += 1
            new = f"{short[:limit - len(str(i)) - 1]}_{i}"
        taken.add(new.lower())
        mapping[name] = new

    def sub(text: str) -> str:
        return rename_identifiers(text, mapping)

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            return {k: (sub(v) if k in _RENAME_KEYS and isinstance(v, str) else walk(v)) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    return type(draft).model_validate(walk(data)), mapping


def rename_identifiers(text: str, mapping: Mapping[str, str]) -> str:
    for old, new in mapping.items():
        text = re.sub(rf"(?<![A-Za-z0-9_]){re.escape(old)}(?![A-Za-z0-9_])", new, text)
    return text


def constraint_evidence(task: Any, *, limit: int = 4) -> list[str]:
    """Zero-LLM numbers behind an infeasibility: for each constraint with a locked definition and a numeric threshold, the range
    its metric takes over the design box (corner/midpoint grid) against the threshold. A metric that is CONSTANT on the box
    (a definition free of every design variable) is named as such, because no search can ever move it."""
    try:
        defs = _definitions(task)
        dvs = _dvs(task)
        names = [str(d.name) for d in dvs]
        keep = set(names) | set(_constants(task))
        consts = {**_BUILTINS, **_constants(task)}
        bounds = {str(d.name): (float(d.lo), float(d.hi)) for d in dvs}
        points = _grid(_axes(dvs, bounds, set()))
    except Exception:  # noqa: BLE001 - evidence is advisory; it must never block planning
        return []
    out: list[str] = []
    for k in getattr(task, "constraints", ()) or ():
        if getattr(k, "threshold", None) is None:
            continue
        port = str(k.metric_port).rsplit(".", 1)[-1]
        r = _resolve(port, defs, keep) if port in names else (_resolve(defs[port][0], defs, keep, skip=port) if port in defs else None)
        if r is None:
            continue
        try:
            vals = [v for v in (eval_rhs_ast(r[1], {**consts, **p}) for p in points) if math.isfinite(v)]
        except Exception:  # noqa: BLE001
            continue
        if not vals:
            continue
        lo, hi = min(vals), max(vals)
        depends = bool(rhs_symbols_of(r[1]) & set(names))
        shape = (f"is the constant {lo:.6g} on the whole box (no design variable moves it)" if not depends or lo == hi
                 else f"spans [{lo:.6g}, {hi:.6g}] over the box")
        out.append(f"{port} {shape} but must satisfy {k.comparator} {float(k.threshold):.6g}")
    return out[:limit]
