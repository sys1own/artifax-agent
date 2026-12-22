"""Deterministic (zero-LLM, zero dynamic-code) feasibility analysis of an auto-completed closed design box.

This is a planning aid, never a certificate: INIT_LOCK, the S6 prover and Falsum remain the authorities. It answers three
questions about a drafted closed-form task, using only the validated `invar.expr.v1` AST evaluator:

1. Does any point of the closed box satisfy every hard constraint? Corners, the midpoint, seeded Halton interior points and
   a pattern-search descent on the total normalized violation, so a strictly interior feasible basin is never missed
   merely because every corner violates something.
2. If not, why? Every violated constraint, the full derivation chain with the value of every term, the best design point,
   and what moving each variable does. Nothing is truncated: this text is the repair model's only view of its mistake.
3. What would fix it without touching a user-stated value? A widened box over AI-assumed bounds (with a verified anchor
   point), or a single AI-assumed constant whose scale is off.
"""
from __future__ import annotations

import math
import random
import re
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable, Mapping, Sequence

from hypo_verify.ir.units import UnitError, parse_unit

from ..service.expression_preflight import (
    eval_orchestration_node,
    orchestration_rhs_node,
    orchestration_rhs_symbols,
)

__all__ = ["BoxAnalysis", "BoxAnchor", "Frozen", "analyze_design_box", "build_box_model", "coherent_si",
           "degeneracy", "is_fundamental_constant", "nonphysical_values",
           "constant_quantities", "operating_points", "unenforced_balances"]

BUILTIN_VALUES = {"pi": math.pi, "e": math.e, "e_euler": math.e}
INTERIOR_SAMPLES = 512
MAX_CORNERS = 1024
_SEED = 0x10
_PENALTY = 1e12
_PRIMES = (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37, 41, 43, 47, 53, 59, 61, 67, 71, 73, 79, 83, 89)
_WIDEN_STAGES = (1.5, 3.0, 5.0, 10.0, 30.0, 100.0)
_CONSTANT_FACTORS = (0.5, 2.0, 0.1, 10.0, 1e-3, 1e3)
# Laws of nature, never "AI scaling choices": the analysis must not propose changing them.
_FUNDAMENTAL = (
    1.380649e-23, 6.62607015e-34, 1.054571817e-34, 299792458.0, 6.6743e-11, 5.670374419e-8, 8.314462618,
    6.02214076e23, 1.602176634e-19, 9.80665, 8.8541878128e-12, 1.25663706212e-6, 96485.33212, 9.1093837015e-31,
    math.log(2.0), math.log(10.0), math.sqrt(2.0), 16.0 / 27.0,        # mathematical constants and limits
)


@dataclass(frozen=True)
class Frozen:
    """What the analysis must not move: everything here was stated by the user (or locked by a parent spec)."""
    endpoints: frozenset[tuple[str, str]] = frozenset()   # (variable, "lo" | "hi")
    constants: frozenset[str] = frozenset()


@dataclass(frozen=True)
class _Var:
    name: str
    unit: str
    lo: float
    hi: float


@dataclass(frozen=True)
class _Con:
    cid: str
    metric: str
    cmp: str
    unit: str
    threshold: float | None          # in coherent SI
    rhs_text: str | None
    rhs_node: dict[str, Any] | None

    @property
    def upper(self) -> bool:
        return self.cmp.startswith("<")

    def text(self) -> str:
        rhs = self.rhs_text if self.rhs_text is not None else f"{self.threshold:g}"
        unit = f" {self.unit}" if self.unit.strip() not in ("", "1") and self.rhs_text is None else ""
        return f"{self.metric} {self.cmp} {rhs}{unit}"


@dataclass
class BoxModel:
    variables: list[_Var]
    constants: dict[str, float]
    units: dict[str, str]
    definitions: dict[str, tuple[str, dict[str, Any]]]
    order: list[str]
    constraints: list[_Con]
    objectives: list[str]
    positive: frozenset[str] = frozenset()   # derived quantities that must stay > 0 once the search leaves the box

    def env(self, values: Sequence[float]) -> dict[str, float]:
        env = dict(BUILTIN_VALUES)
        env.update(self.constants)
        env.update({v.name: x for v, x in zip(self.variables, values)})
        for symbol in self.order:
            text_node = self.definitions[symbol]
            try:
                value = eval_orchestration_node(text_node[1], env)
            except (ArithmeticError, ValueError, KeyError):
                value = math.nan
            env[symbol] = value if math.isfinite(value) else math.nan
        return env

    def unphysical(self, env: dict[str, float]) -> bool:
        """A quantity that is positive all over the declared box (a temperature, a mass) turned zero or negative."""
        return any(not env.get(symbol, math.nan) > 0 for symbol in self.positive)

    def dependencies(self, symbols: Iterable[str]) -> set[str]:
        """Every symbol the given ones are computed from (inclusive)."""
        found: set[str] = set()
        todo = list(symbols)
        while todo:
            name = todo.pop()
            if name in found:
                continue
            found.add(name)
            if name in self.definitions:
                try:
                    todo.extend(orchestration_rhs_symbols(self.definitions[name][0]) - found)
                except ValueError:
                    pass
        return found

    def constraint_symbols(self, con: _Con) -> set[str]:
        symbols = {con.metric}
        if con.rhs_text is not None:
            try:
                symbols |= set(orchestration_rhs_symbols(con.rhs_text))
            except ValueError:
                pass
        return self.dependencies(symbols)


def _si_value(value: float, unit: str) -> float:
    try:
        parsed = parse_unit(unit) if str(unit).strip() else None
        if parsed is None:
            return value
        return value * float(parsed.scale) + float(parsed.offset)
    except (UnitError, ValueError, TypeError, ZeroDivisionError):
        return value


def coherent_si(cand: Any) -> bool:
    """Every input is written in coherent SI, so the raw numbers can be put straight into the algebra."""
    constants = getattr(cand, "global_constants", None)
    if constants is None:
        constants = getattr(cand, "constants", ())
    for item in (*cand.design_variables, *constants):
        unit = str(item.unit_expr).strip()
        if unit in ("", "1"):
            continue
        try:
            parsed = parse_unit(unit)
            if parsed.scale != 1 or parsed.offset:
                return False
        except (UnitError, ValueError, TypeError):
            return False
    return True


def _closed_only(model: BoxModel) -> BoxModel:
    """Drop what cannot be evaluated here: a metric some component still has to produce is unknown, not infeasible."""
    known = set(BUILTIN_VALUES) | set(model.constants) | {v.name for v in model.variables}
    memo: dict[str, bool] = {}

    def closed(symbol: str, stack: frozenset[str]) -> bool:
        if symbol in known:
            return True
        if symbol in stack or symbol not in model.definitions:
            return False
        if symbol not in memo:
            memo[symbol] = all(closed(dep, stack | {symbol})
                               for dep in orchestration_rhs_symbols(model.definitions[symbol][0]))
        return memo[symbol]

    def usable(con: _Con) -> bool:
        names = {con.metric}
        if con.rhs_text is not None:
            names |= set(orchestration_rhs_symbols(con.rhs_text))
        return all(closed(name, frozenset()) for name in names)

    return replace(model, constraints=[c for c in model.constraints if usable(c)],
                   objectives=[o for o in model.objectives if closed(o, frozenset())])


def build_box_model(cand: Any) -> BoxModel:
    """Build the evaluable model of a planner directive / TaskSpecDraft-shaped candidate."""
    constants = getattr(cand, "global_constants", None)
    if constants is None:
        constants = getattr(cand, "constants", ())
    variables = [_Var(d.name, str(d.unit_expr), float(d.lo), float(d.hi)) for d in cand.design_variables]
    values = {c.name: float(c.value) for c in constants}
    units = {c.name: str(c.unit_expr) for c in constants}
    units.update({v.name: v.unit for v in variables})
    direct = set(values) | {v.name for v in variables}

    definitions: dict[str, tuple[str, dict[str, Any]]] = {}

    def define(symbol: str, expr: str, unit: str) -> None:
        if not symbol.isidentifier() or symbol in direct or symbol in definitions:
            return
        try:
            definitions[symbol] = (expr, orchestration_rhs_node(expr))
        except ValueError:
            return
        units.setdefault(symbol, unit)

    for eq in cand.governing_equations:
        define(eq.lhs_expr.strip(), eq.rhs_expr, str(eq.unit_expr))
    for item in (*cand.objectives, *cand.constraints):
        if getattr(item, "definition_expr", None):
            define(str(item.metric_port).rsplit(".", 1)[-1], item.definition_expr, str(item.unit_expr))

    order: list[str] = []
    seen: set[str] = set()

    def visit(symbol: str, stack: frozenset[str]) -> None:
        if symbol in seen or symbol in stack or symbol not in definitions:
            return
        for dep in sorted(orchestration_rhs_symbols(definitions[symbol][0])):
            visit(dep, stack | {symbol})
        seen.add(symbol)
        order.append(symbol)

    for symbol in definitions:
        visit(symbol, frozenset())

    constraints: list[_Con] = []
    for con in cand.constraints:
        metric = str(con.metric_port).rsplit(".", 1)[-1]
        rhs_node, rhs_text, threshold = None, None, None
        if con.rhs_expr:
            try:
                rhs_node, rhs_text = orchestration_rhs_node(con.rhs_expr), con.rhs_expr
            except ValueError:
                continue
        elif con.threshold is not None:
            threshold = _si_value(float(con.threshold), str(con.unit_expr))
        else:
            continue
        constraints.append(_Con(con.constraint_id, metric, con.comparator, str(con.unit_expr), threshold, rhs_text, rhs_node))
    objectives = [str(o.metric_port).rsplit(".", 1)[-1] for o in cand.objectives]
    return BoxModel(variables, values, units, definitions, order, constraints, objectives)


# ---------------------------------------------------------------------------------------------------- evaluation
@dataclass
class _Eval:
    values: tuple[float, ...]
    env: dict[str, float]
    rows: list[tuple[_Con, float, float, float, bool]]   # constraint, lhs, rhs, margin (>0 good), satisfied
    total: float
    min_margin: float
    feasible: bool
    pole: bool


def _evaluate(model: BoxModel, values: Sequence[float], refs: dict[str, float]) -> _Eval:
    env = model.env(values)
    rows: list[tuple[_Con, float, float, float, bool]] = []
    total, worst, min_margin, pole = 0.0, 0.0, math.inf, False
    for con in model.constraints:
        lhs = env.get(con.metric, math.nan)
        if con.rhs_node is not None:
            rhs = eval_orchestration_node(con.rhs_node, env)
        else:
            rhs = float(con.threshold)  # type: ignore[arg-type]
        if not (math.isfinite(lhs) and math.isfinite(rhs)):
            rows.append((con, lhs, rhs, -_PENALTY, False))
            total, worst, min_margin, pole = total + _PENALTY, _PENALTY, -_PENALTY, True
            continue
        slack = rhs - lhs if con.upper else lhs - rhs
        scale = abs(rhs) or refs.get(con.cid) or 1.0
        margin = slack / scale
        ok = slack > 0 if con.cmp in ("<", ">") else slack >= 0
        violation = 0.0 if ok else min(max(-margin, 1e-12), _PENALTY)
        rows.append((con, lhs, rhs, margin, ok))
        total += violation
        worst = max(worst, violation)
        min_margin = min(min_margin, margin)
    finite = all(math.isfinite(env.get(m, 0.0)) for m in model.objectives) and not model.unphysical(env)
    if not finite:
        pole, total = True, total + _PENALTY
    feasible = finite and all(r[4] for r in rows)
    return _Eval(tuple(values), env, rows, total + worst, min_margin, feasible, pole)


def _log_scaled(lo: float, hi: float) -> bool:
    return lo > 0 and hi / lo >= 100.0


def _to_values(model: BoxModel, u: Sequence[float]) -> list[float]:
    out = []
    for v, x in zip(model.variables, u):
        x = min(1.0, max(0.0, x))
        if _log_scaled(v.lo, v.hi):
            value = v.lo * (v.hi / v.lo) ** x
        else:
            value = v.lo + (v.hi - v.lo) * x
        out.append(min(v.hi, max(v.lo, value)))
    return out


def _to_unit(model: BoxModel, values: Sequence[float]) -> list[float]:
    out = []
    for v, value in zip(model.variables, values):
        if _log_scaled(v.lo, v.hi):
            x = math.log(max(value, v.lo) / v.lo) / math.log(v.hi / v.lo)
        else:
            x = (value - v.lo) / (v.hi - v.lo) if v.hi > v.lo else 0.0
        out.append(min(1.0, max(0.0, x)))
    return out


def _halton(index: int, base: int) -> float:
    fraction, result = 1.0, 0.0
    while index > 0:
        fraction /= base
        result += fraction * (index % base)
        index //= base
    return result


def _box_points(dim: int, samples: int) -> tuple[list[list[float]], list[list[float]]]:
    """(corners + midpoint, interior) points of the unit cube; fully deterministic."""
    rng = random.Random(_SEED)
    if dim <= 10 and 2 ** dim <= MAX_CORNERS:
        corners = [[float((k >> i) & 1) for i in range(dim)] for k in range(2 ** dim)]
    else:
        corners = [[0.0] * dim, [1.0] * dim]
        corners += [[float(rng.randrange(2)) for _ in range(dim)] for _ in range(MAX_CORNERS // 2)]
    interior = [[_halton(k, _PRIMES[i]) if i < len(_PRIMES) else rng.random() for i in range(dim)]
                for k in range(1, samples + 1)]
    return [[0.5] * dim, *corners], interior


def _pattern_search(score: Callable[[list[float]], float], start: list[float], budget: int,
                    stop_at: float | None = None) -> list[float]:
    """Deterministic compass + random-direction descent inside the unit cube."""
    rng = random.Random(_SEED + 1)
    dim = len(start)
    best, value, step, used = list(start), score(start), 0.25, 0
    while step > 1e-7 and used < budget and not (stop_at is not None and value <= stop_at):
        directions = [[s if j == i else 0.0 for j in range(dim)] for i in range(dim) for s in (1.0, -1.0)]
        for _ in range(dim + 1):
            vector = [rng.gauss(0.0, 1.0) for _ in range(dim)]
            norm = math.sqrt(sum(x * x for x in vector)) or 1.0
            directions.append([x / norm for x in vector])
        for direction in directions:
            cand = [min(1.0, max(0.0, a + step * b)) for a, b in zip(best, direction)]
            if cand == best:
                continue
            got = score(cand)
            used += 1
            if got < value:
                best, value, step = cand, got, min(0.5, step * 1.6)
                break
        else:
            step *= 0.5
    return best


@dataclass
class _Probe:
    witness: _Eval | None
    best: _Eval
    feasible_fraction: float
    evaluated: int


def _probe(model: BoxModel, *, samples: int = INTERIOR_SAMPLES, starts: int = 12, budget: int = 400,
           maximize_margin: bool = True) -> _Probe:
    dim = len(model.variables)
    edge, interior = _box_points(dim, samples)
    # reference magnitude for constraints whose right-hand side is zero
    refs: dict[str, float] = {}
    probes = [model.env(_to_values(model, u)) for u in interior[:32]]
    for con in model.constraints:
        mags = sorted(abs(env.get(con.metric, math.nan)) for env in probes if math.isfinite(env.get(con.metric, math.nan)))
        if mags and mags[len(mags) // 2] > 0:
            refs[con.cid] = mags[len(mags) // 2]
    evals = [_evaluate(model, _to_values(model, u), refs) for u in edge]
    inner = [_evaluate(model, _to_values(model, u), refs) for u in interior]
    fraction = sum(1 for e in inner if e.feasible) / max(1, len(inner))
    evals += inner
    feasible = [e for e in evals if e.feasible]
    best = min(evals, key=lambda e: e.total)
    if not feasible:
        ranked = sorted(evals, key=lambda e: e.total)
        chosen: list[list[float]] = []
        for entry in ranked:
            u = _to_unit(model, entry.values)
            if all(max(abs(a - b) for a, b in zip(u, other)) > 0.1 for other in chosen):
                chosen.append(u)
            if len(chosen) >= starts:
                break
        for u in chosen:
            end = _pattern_search(lambda p: _evaluate(model, _to_values(model, p), refs).total, u, budget, stop_at=0.0)
            entry = _evaluate(model, _to_values(model, end), refs)
            if entry.total < best.total:
                best = entry
            if entry.feasible:
                feasible = [entry]
                break
    witness = max(feasible, key=lambda e: e.min_margin) if feasible else None
    if witness is not None and maximize_margin and model.constraints and witness.min_margin < 0.05:
        def negative_margin(p: list[float]) -> float:
            got = _evaluate(model, _to_values(model, p), refs)
            return -got.min_margin if got.feasible else 1.0 + got.total

        end = _pattern_search(negative_margin, _to_unit(model, witness.values), budget)
        entry = _evaluate(model, _to_values(model, end), refs)
        if entry.feasible and entry.min_margin > witness.min_margin:
            witness = entry
    return _Probe(witness, witness or best, fraction, len(evals))


# ---------------------------------------------------------------------------------------------------- repairs
def is_fundamental_constant(value: float) -> bool:
    return any(abs(value - ref) <= 3e-3 * abs(ref) for ref in _FUNDAMENTAL)


def _dimensionless_fraction(unit: str, lo: float, hi: float) -> bool:
    return str(unit).strip() in ("", "1") and 0.0 <= lo and hi <= 1.0


def _widen(model: BoxModel, factor: float, frozen: Frozen) -> list[_Var]:
    out = []
    for v in model.variables:
        lo, hi = v.lo, v.hi
        if (v.name, "lo") not in frozen.endpoints:
            lo = lo / factor if lo > 0 else (lo * factor if lo < 0 else lo)
        if (v.name, "hi") not in frozen.endpoints:
            hi = hi * factor if hi > 0 else (hi / factor if hi < 0 else hi)
            if _dimensionless_fraction(v.unit, v.lo, v.hi):
                hi = min(1.0, hi)
        out.append(_Var(v.name, v.unit, lo, hi))
    return out


def _guarded(model: BoxModel) -> BoxModel:
    """The model to use outside the declared box: a repair may not rely on a positive quantity changing sign."""
    edge, interior = _box_points(len(model.variables), 128)
    envs = [model.env(_to_values(model, u)) for u in (*edge, *interior)]
    return replace(model, positive=frozenset(s for s in model.order if all(env[s] > 0 for env in envs)))


def _round_sig(value: float, up: bool, digits: int = 3) -> float:
    if value == 0 or not math.isfinite(value):
        return value
    quantum = 10.0 ** (math.floor(math.log10(abs(value))) - digits + 1)
    steps = value / quantum
    rounded = (math.ceil(steps - 1e-9) if up else math.floor(steps + 1e-9)) * quantum
    return float(f"{rounded:.{digits}g}")


@dataclass(frozen=True)
class BoxAnchor:
    point: dict[str, float]
    bounds: dict[str, tuple[float, float]]                      # every variable's suggested bounds
    changed: tuple[tuple[str, float, float, float, float], ...]  # name, old_lo, old_hi, new_lo, new_hi
    metrics: dict[str, float]
    min_margin: float
    expansion: float                                            # largest endpoint ratio of the suggested change


def _anchor_search(model: BoxModel, frozen: Frozen) -> BoxAnchor | None:
    model = _guarded(model)
    previous: list[_Var] | None = None
    for factor in _WIDEN_STAGES:
        widened = _widen(model, factor, frozen)
        if widened == previous or widened == model.variables:
            previous = widened
            continue
        previous = widened
        wide = replace(model, variables=widened)
        probe = _probe(wide, samples=256, starts=8)
        if probe.witness is None:
            continue
        witness = probe.witness
        target = min(0.05, max(0.0, witness.min_margin * 0.5))
        refs: dict[str, float] = {}
        point = list(witness.values)
        for _sweep in range(3):
            for i, v in enumerate(model.variables):
                if v.lo <= point[i] <= v.hi:
                    continue
                edge = v.lo if point[i] < v.lo else v.hi
                inside, outside = edge, point[i]
                trial = [*point[:i], edge, *point[i + 1:]]
                got = _evaluate(wide, trial, refs)
                if got.feasible and got.min_margin >= target:
                    point = trial
                    continue
                for _ in range(40):
                    mid = 0.5 * (inside + outside)
                    got = _evaluate(wide, [*point[:i], mid, *point[i + 1:]], refs)
                    if got.feasible and got.min_margin >= target:
                        outside = mid
                    else:
                        inside = mid
                point[i] = outside
        final = _evaluate(wide, point, refs)
        if not final.feasible:
            final = witness
        bounds: dict[str, tuple[float, float]] = {}
        changed: list[tuple[str, float, float, float, float]] = []
        expansion = 1.0
        for v, w, x in zip(model.variables, widened, final.values):
            lo, hi = v.lo, v.hi
            if x < v.lo:
                lo = max(w.lo, _round_sig(x / 1.15 if x > 0 else x * 1.15, up=False))
                expansion = max(expansion, v.lo / lo if lo > 0 else factor)
            elif x > v.hi:
                hi = min(w.hi, _round_sig(x * 1.15 if x > 0 else x / 1.15, up=True))
                expansion = max(expansion, hi / v.hi if v.hi > 0 else factor)
            bounds[v.name] = (lo, hi)
            if (lo, hi) != (v.lo, v.hi):
                changed.append((v.name, v.lo, v.hi, lo, hi))
        if not changed:
            continue
        metrics = {con.metric: final.env.get(con.metric, math.nan) for con in model.constraints}
        return BoxAnchor({v.name: x for v, x in zip(model.variables, final.values)}, bounds, tuple(changed), metrics,
                         final.min_margin, expansion)
    return None


def _constant_fixes(model: BoxModel, symbols: set[str], frozen: Frozen) -> list[tuple[str, float, float]]:
    """(constant, factor, new value) for AI-assumed constants whose rescaling alone makes the declared box feasible."""
    out: list[tuple[str, float, float]] = []
    model = _guarded(model)
    tried = 0
    for name in sorted(symbols & set(model.constants)):
        value = model.constants[name]
        if name in frozen.constants or value == 0 or is_fundamental_constant(value):
            continue
        tried += 1
        if tried > 10 or len(out) >= 4:
            break
        fraction = _dimensionless_fraction(model.units.get(name, ""), value, value)
        for factor in _CONSTANT_FACTORS:
            new = min(1.0, value * factor) if fraction else value * factor
            if new == value:
                continue
            probe = _probe(replace(model, constants={**model.constants, name: new}), samples=96, starts=4, budget=150,
                           maximize_margin=False)
            if probe.witness is not None:
                out.append((name, new / value, new))
                break
    return out


# ---------------------------------------------------------------------------------------------------- reporting
def _num(value: float) -> str:
    return f"{value:.6g}" if math.isfinite(value) else "undefined (division by zero or out of domain)"


def _unit_text(model: BoxModel, symbol: str) -> str:
    unit = str(model.units.get(symbol, "")).strip()
    return f" {unit}" if unit not in ("", "1") else ""


def _additive_terms(expr: str) -> list[str]:
    """Top-level `+` / `-` operands of one infix expression (display only)."""
    terms, depth, start = [], 0, 0
    for i, ch in enumerate(expr):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch in "+-" and depth == 0:
            before = expr[:i].rstrip()
            if not before or before[-1] in "*/^(+-" or (len(before) >= 2 and before[-1] in "eE" and before[-2].isdigit()):
                continue
            terms.append(expr[start:i].strip())
            start = i if ch == "-" else i + 1
    terms.append(expr[start:].strip())
    return terms if len(terms) >= 2 else []


def _chain_lines(model: BoxModel, env: dict[str, float], symbols: set[str], frozen: Frozen) -> list[str]:
    lines = []
    for symbol in model.order:
        if symbol not in symbols:
            continue
        text = model.definitions[symbol][0]
        line = f"- {symbol} = {text} = {_num(env.get(symbol, math.nan))}{_unit_text(model, symbol)}"
        parts = []
        for term in _additive_terms(text):
            try:
                value = eval_orchestration_node(orchestration_rhs_node(term), env)
            except (ValueError, ArithmeticError):
                continue
            parts.append(f"{term} -> {_num(value)}")
        if parts:
            line += "   [terms: " + "; ".join(parts) + "]"
        lines.append(line)
    for name in sorted(symbols & set(model.constants)):
        owner = "user-stated, do not change" if name in frozen.constants else "AI-assumed"
        lines.append(f"- constant {name} = {_num(model.constants[name])}{_unit_text(model, name)} ({owner})")
    return lines


def _judged_name(con: _Con) -> str:
    return con.metric if con.rhs_text is None else f"{con.metric} - ({con.rhs_text})"


def _judged(con: _Con, env: dict[str, float]) -> float:
    """What a constraint is judged on: the metric, or its excess over a right-hand side that moves with the design."""
    value = env.get(con.metric, math.nan)
    if con.rhs_node is None:
        return value
    try:
        return value - eval_orchestration_node(con.rhs_node, env)
    except (ArithmeticError, ValueError, KeyError):
        return math.nan


def _extreme(model: BoxModel, con: _Con, variables: list[_Var]) -> float:
    """Best judged value of one constraint over a box, ignoring every other constraint."""
    alone = replace(model, variables=variables, constraints=[con], objectives=[])
    sign = 1.0 if con.upper else -1.0
    edge, interior = _box_points(len(variables), 128)

    def score(u: list[float]) -> float:
        env = alone.env(_to_values(alone, u))
        value = _judged(con, env)
        return sign * value if math.isfinite(value) and not alone.unphysical(env) else math.inf

    ranked = sorted([*edge, *interior], key=score)[:4]
    return sign * min(score(_pattern_search(score, u, 200)) for u in ranked)


def _sensitivity_lines(model: BoxModel, con: _Con, best: _Eval, frozen: Frozen) -> list[str]:
    lines = []
    name = _judged_name(con)
    base = _judged(con, best.env)
    refs: dict[str, float] = {}

    def at(i: int, x: float) -> _Eval:
        return _evaluate(model, [*best.values[:i], x, *best.values[i + 1:]], refs)

    def gap(entry: _Eval) -> float:
        for c, _lhs, _rhs, margin, _ok in entry.rows:
            if c.cid == con.cid:
                return -margin
        return math.inf

    for i, v in enumerate(model.variables):
        x = best.values[i]
        span = v.hi - v.lo
        where = "pinned at lo" if x - v.lo <= 1e-6 * span else ("pinned at hi" if v.hi - x <= 1e-6 * span else "interior")
        low = v.lo / 4 if v.lo > 0 else v.lo * 4
        high = v.hi * 4 if v.hi > 0 else v.hi / 4
        if _dimensionless_fraction(v.unit, v.lo, v.hi):
            high = min(1.0, high)
        effects = []
        for label, probe_x in (("lowering lo", low), ("raising hi", high)):
            value = at(i, probe_x)
            metric = _judged(con, value.env)
            if probe_x == (v.lo if label == "lowering lo" else v.hi):
                continue
            if gap(value) < gap(best) - 1e-3 * abs(gap(best)):
                effects.append(f"{label} helps ({v.name}={probe_x:g} gives {name}={_num(metric)})")
            elif math.isfinite(metric) and abs(metric - base) <= 1e-3 * abs(base or 1.0):
                effects.append(f"{label} has no effect ({v.name}={probe_x:g} gives {name}={_num(metric)})")
            else:
                effects.append(f"{label} does not help ({v.name}={probe_x:g} gives {name}={_num(metric)})")
        step = 0.01 * span
        left, right = max(v.lo, x - step), min(v.hi, x + step)
        slope = (_judged(con, at(i, right).env) - _judged(con, at(i, left).env)) / (right - left)
        owner = [end for end in ("lo", "hi") if (v.name, end) in frozen.endpoints]
        note = f"; user-stated {'/'.join(owner)} must not move" if owner else ""
        lines.append(f"- {v.name} = {_num(x)}{_unit_text(model, v.name)} in [{v.lo:g}, {v.hi:g}] ({where}{note}); "
                     f"d({name})/d({v.name}) = {_num(slope)}; " + "; ".join(effects))
    return lines


@dataclass
class BoxAnalysis:
    feasible: bool
    witness: dict[str, float] | None = None
    feasible_fraction: float = 0.0
    min_margin: float = 0.0
    violation: float = 0.0
    violated: tuple[str, ...] = ()
    summary: str = ""
    report: str = ""
    anchor: BoxAnchor | None = None
    constant_fixes: list[tuple[str, float, float]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def analyze_design_box(cand: Any, *, frozen: Frozen = Frozen(), repairs: bool = True,
                       closed_only: bool = False) -> BoxAnalysis:
    """Feasibility of the candidate's closed box, with (when infeasible and `repairs`) the diagnosis and safe repairs.

    `closed_only` judges just the constraints that close over variables and constants; the rest is left to the engine."""
    model = build_box_model(cand)
    if closed_only:
        model = _closed_only(model)
    if not model.variables or not model.constraints:
        return BoxAnalysis(True, feasible_fraction=1.0)
    probe = _probe(model)
    if probe.witness is not None:
        witness = probe.witness
        result = BoxAnalysis(True, {v.name: x for v, x in zip(model.variables, witness.values)},
                             probe.feasible_fraction, witness.min_margin)
        if probe.feasible_fraction < 0.005:
            result.warnings.append(
                f"knife-edge design box: only {probe.feasible_fraction:.2%} of interior samples satisfy every hard "
                f"constraint (best margin {witness.min_margin:.2%}); the search may have to work to find that region")
        elif probe.feasible_fraction >= 1.0 and witness.min_margin > 0.5:
            result.warnings.append("every hard constraint holds at every sampled design; the constraints are inactive")
        return result

    best = probe.best
    failing = [(con, lhs, rhs) for con, lhs, rhs, _margin, ok in best.rows if not ok]
    head, violated_lines, symbols = [], [], set()
    for con, lhs, rhs in failing:
        symbols |= model.constraint_symbols(con)
        if math.isfinite(lhs) and math.isfinite(rhs):
            ratio = ""
            if lhs > 0 and rhs > 0:
                over = lhs / rhs if con.upper else rhs / lhs
                ratio = f", {over:.3g}x {'over the limit' if con.upper else 'short of the floor'}"
            got = f"best {con.metric} = {_num(lhs)} (limit {_num(rhs)}{ratio})"
        else:
            got = f"{con.metric} is undefined (division by zero or out of domain) across the box"
        head.append(f"{con.cid} ({con.text()}): {got}")
        violated_lines.append(f"- {con.cid}: {con.text()}; {got}")
    if not head:
        head = ["an objective is undefined (division by zero or out of domain) across the box"]
        symbols = model.dependencies(model.objectives)
    summary = ("AUTO_MODEB_BOX_INFEASIBLE: no point of the closed design box satisfies every hard constraint; "
               + "; ".join(head[:3]))
    point = ", ".join(f"{v.name}={_num(x)}" for v, x in zip(model.variables, best.values))
    lines = [summary, f"Searched {probe.evaluated} points (corners, midpoint, interior samples) plus local descent.",
             "Violated at the best design point:", *violated_lines, f"Best design point: {point}",
             "Derivation at that point (every governing value):", *_chain_lines(model, best.env, symbols, frozen)]
    analysis = BoxAnalysis(False, feasible_fraction=0.0, min_margin=best.min_margin, violation=best.total,
                           violated=tuple(con.cid for con, _l, _r in failing), summary=summary)
    if failing and repairs:
        worst = max(failing, key=lambda f: max((-m for c, _l, _r, m, _o in best.rows if c.cid == f[0].cid), default=0))[0]
        judged = _judged_name(worst)
        lines.append(f"What each design variable does to {judged}"
                     + (f" (must be {worst.cmp} 0):" if worst.rhs_text is not None else ":"))
        lines += _sensitivity_lines(model, worst, best, frozen)
        word = "lowest" if worst.upper else "highest"
        inside = _extreme(model, worst, model.variables)
        outside = _extreme(_guarded(model), worst, _widen(model, 100.0, frozen))
        lines.append(f"The {word} {judged} anywhere in the declared box is {_num(inside)}; with every AI-assumed "
                     f"bound widened 100x it is {_num(outside)}.")
        analysis.anchor = _anchor_search(model, frozen)
        analysis.constant_fixes = _constant_fixes(model, symbols, frozen)
        anchor = analysis.anchor
        if anchor is not None:
            moved = "; ".join(f"{n} from [{a:g}, {b:g}] to [{c:g}, {d:g}]" for n, a, b, c, d in anchor.changed)
            at = ", ".join(f"{n}={_num(x)}" for n, x in anchor.point.items())
            got = ", ".join(f"{m}={_num(x)}" for m, x in anchor.metrics.items())
            lines.append(f"VERIFIED FEASIBLE ANCHOR (every constraint holds): {at} giving {got}. "
                         f"A box that contains it: change AI-assumed bounds {moved}."
                         + (" This is a large change: check first that the equations and constants are physically right."
                            if anchor.expansion > 5 else ""))
        else:
            lines.append(f"WIDENING VARIABLE BOUNDS ALONE IS NOT SUFFICIENT: no point satisfies the constraints even with "
                         f"every AI-assumed bound widened 100x (the {word} reachable {judged} is {_num(outside)}, with every "
                         "positive quantity kept positive). "
                         "Fix the equation scaling, an AI-assumed constant, or the AI-assumed operating regime so the "
                         "governing algebra is physically self-consistent. Offending chain: "
                         + ", ".join(s for s in model.order if s in symbols) + ".")
        for name, factor, new in analysis.constant_fixes:
            lines.append(f"Suspect AI-assumed constant: {name} = {_num(model.constants[name])}{_unit_text(model, name)}; "
                         f"with {name} = {_num(new)} ({factor:.3g}x) the declared box becomes feasible. Check its unit "
                         "and order of magnitude (e.g. kJ vs J, MPa vs Pa).")
    analysis.report = "\n".join(lines)
    return analysis


def degeneracy(cand: Any) -> tuple[set[str], bool]:
    """(constraints that hold at every sampled design, whether one design is best for every objective).

    Judged only where the whole box can be evaluated here: a constraint or objective some component or implicit balance
    still has to produce is never called inactive or non-conflicting."""
    model = _closed_only(build_box_model(cand))
    if not model.variables:
        return set(), False
    edge, interior = _box_points(len(model.variables), INTERIOR_SAMPLES)
    evals = [_evaluate(model, _to_values(model, u), {}) for u in (*edge, *interior)]
    inactive = {con.cid for i, con in enumerate(model.constraints)
                if all(len(e.rows) > i and e.rows[i][4] for e in evals)}

    directions = {str(o.metric_port).rsplit(".", 1)[-1]: -1.0 if o.direction == "MAXIMIZE" else 1.0
                  for o in cand.objectives}
    names = [n for n in model.objectives if n in directions]
    # a limit that cannot be evaluated here (an implicit balance) may be exactly what makes the objectives trade off
    if len(names) < 2 or len(names) != len(cand.objectives) or len(model.constraints) != len(cand.constraints):
        return inactive, False
    points = [[directions[n] * e.env.get(n, math.nan) for n in names] for e in evals if e.feasible]
    points = [p for p in points if all(math.isfinite(x) for x in p)]
    if len(points) < 2:
        return inactive, False
    ideal = [min(p[i] for p in points) for i in range(len(names))]
    spans = [max(p[i] for p in points) - ideal[i] for i in range(len(names))]
    one_point = any(all(p[i] - ideal[i] <= 1e-9 * max(spans[i], abs(ideal[i]), 1e-30) for i in range(len(names)))
                    for p in points)
    return inactive, one_point


# Q^7 (mass, length, time, current, temperature, amount, luminous) of quantities that have no negative values.
_TEMPERATURE = (0, 0, 0, 0, 1, 0, 0)
_NEVER_NEGATIVE: Mapping[tuple[int, ...], str] = {
    _TEMPERATURE: "absolute temperature",
    (1, 0, 0, 0, 0, 0, 0): "mass",
    (1, -3, 0, 0, 0, 0, 0): "density",
    (0, 2, 0, 0, 0, 0, 0): "area",
    (0, 3, 0, 0, 0, 0, 0): "volume",
    (0, 1, 0, 0, 0, 0, 0): "length",
    (1, -1, -2, 0, 0, 0, 0): "absolute pressure",
    (0, 1, -1, 0, 0, 0, 0): "speed",
    (1, 0, -1, 0, 0, 0, 0): "mass flow rate",
    (1, 2, -3, 0, 0, 0, 0): "power",
    (1, 2, -2, 0, 0, 0, 0): "energy",
    (1, 1, -3, 0, -1, 0, 0): "thermal conductivity",
    (1, 0, -3, 0, -1, 0, 0): "heat transfer coefficient",
    (0, 2, -2, 0, -1, 0, 0): "specific heat",
    (1, -1, -1, 0, 0, 0, 0): "viscosity",
}
# names and descriptions of signed quantities: differences, net balances, deflections, stresses, enthalpies
_SIGNED_TOKENS = frozenset({"delta", "diff", "difference", "rise", "drop", "change", "net", "margin", "offset", "excess",
                            "theta", "deflection", "displacement", "stress", "sigma", "torque", "moment", "error",
                            "slack", "surplus", "headroom", "enthalpy", "gibbs", "potential", "dh", "dg"})
_SIGNED_NAME = re.compile(r"^(?:delta|Delta|DELTA|d[TPp](?![a-z])|d_[TP](?![a-z]))")
_SIGNED_TEXT = re.compile(r"(?i)\b(?:differen\w*|(?:temperature|pressure)\s+(?:rise|drop|change|increment|margin|loss)|"
                          r"change\s+in|net|deflection|displacement|offset|stress|torque|bending\s+moment|signed|"
                          r"deviation|enthalpy|free\s+energy|potential\s+energy)\b")
_EFFICIENCY_TOKENS = frozenset({"eta", "efficiency"})


def _dim(unit: str) -> tuple[Any, ...] | None:
    try:
        parsed = parse_unit(unit) if str(unit).strip() else parse_unit("1")
    except (UnitError, ValueError, TypeError):
        return None
    return tuple(parsed.dim) if parsed.scale == 1 and not parsed.offset else None


def _tokens(name: str) -> set[str]:
    return {t.lower() for t in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+", name)}


def _descriptions(cand: Any) -> dict[str, str]:
    """What the draft itself says each quantity is (constraint descriptions, objective ids, law descriptions)."""
    found: dict[str, list[str]] = {}
    for con in cand.constraints:
        found.setdefault(str(con.metric_port).rsplit(".", 1)[-1], []).append(str(getattr(con, "description", "") or ""))
    for objective in cand.objectives:
        name = str(objective.metric_port).rsplit(".", 1)[-1]
        found.setdefault(name, []).append(str(objective.objective_id).replace("_", " "))
    for eq in cand.governing_equations:
        text = f"{getattr(eq, 'description', '') or ''} {str(getattr(eq, 'equation_id', '') or '').replace('_', ' ')}"
        found.setdefault(eq.lhs_expr.strip(), []).append(text)
    return {name: " ".join(parts) for name, parts in found.items()}


def _physical_range(symbol: str, unit: str, text: str) -> tuple[str, float, float | None] | None:
    """(kind, lower limit, upper limit) of a quantity that cannot take every real value; None when it can."""
    dim = _dim(unit)
    if dim is None:
        return None
    tokens = _tokens(symbol)
    if not any(dim):
        named = (tokens & _EFFICIENCY_TOKENS) or re.match(r"(?:eta|Eta)", symbol) or re.search(r"(?i)\befficiency\b", text)
        return ("efficiency", 0.0, 1.0) if named else None
    kind = _NEVER_NEGATIVE.get(dim)
    if kind is None or _SIGNED_NAME.match(symbol) or (tokens & _SIGNED_TOKENS) or _SIGNED_TEXT.search(text):
        return None
    return kind, 0.0, None


def nonphysical_values(cand: Any, assumed: Iterable[str] | None = None) -> list[tuple[str, str, float, dict[str, float]]]:
    """(quantity, unit, worst value, design) of every quantity that leaves its physical range on the feasible region: a
    negative temperature, mass, area, pressure, speed, power and so on, or an efficiency above one.

    A limit satisfied by such a value (a wall at -500 K is "below 1600 K") means a law or constant is wrong. With
    `assumed`, only quantities that depend on an AI-assumed law, constant or range are reported: the user's own physics
    is never second-guessed."""
    if not coherent_si(cand):
        return []
    model = _closed_only(build_box_model(cand))
    if not model.variables:
        return []
    texts = _descriptions(cand)
    assumed_set = None if assumed is None else set(assumed)
    percent = {con.metric for con in model.constraints if con.threshold is not None and con.threshold > 1.5}
    watched: dict[str, tuple[str, float, float | None]] = {}
    for symbol in (*model.definitions, *(v.name for v in model.variables), *model.constants):
        rule = _physical_range(symbol, model.units.get(symbol, "1"), texts.get(symbol, ""))
        if rule is None or (assumed_set is not None and not model.dependencies([symbol]) & assumed_set):
            continue
        if rule[0] == "efficiency" and symbol in percent:
            rule = ("efficiency", 0.0, 100.0)
        watched[symbol] = rule
    if not watched:
        return []

    edge, interior = _box_points(len(model.variables), INTERIOR_SAMPLES)
    evals = [_evaluate(model, _to_values(model, u), {}) for u in (*edge, *interior)]
    region = [e for e in evals if e.feasible] or evals
    worst: dict[str, tuple[float, float, tuple[float, ...]]] = {}
    for e in region:
        for name, (kind, low, high) in watched.items():
            value = e.env.get(name, math.nan)
            if not math.isfinite(value):
                continue
            if kind == "absolute temperature":
                excess = low - value if value <= 1e-9 else -1.0
            else:
                excess = low - value if value < low - 1e-9 else (value - high if high is not None and value > high + 1e-9
                                                                 else -1.0)
            if excess >= 0 and (name not in worst or excess > worst[name][0]):
                worst[name] = (excess, value, e.values)
    return [(name, model.units.get(name, "1"), value, {v.name: x for v, x in zip(model.variables, values)})
            for name, (_excess, value, values) in worst.items()]


def unenforced_balances(cand: Any, assumed: Iterable[str]) -> list[tuple[str, str]]:
    """(symbol, law) of assumed laws that compare two design-dependent quantities and are read by nothing.

    Such a law is a balance written as a leftover (`residual = inflow - outflow`): the two sides are never made equal,
    so whatever state should have followed from the balance is still chosen freely."""
    model = build_box_model(cand)
    designs = {v.name for v in model.variables}
    read: set[str] = set(model.objectives)
    for con in model.constraints:
        read |= {con.metric} | (_names(con.rhs_text) if con.rhs_text else set())
    for eq in cand.governing_equations:
        lhs = eq.lhs_expr.strip()
        read |= _names(eq.rhs_expr) | (set() if lhs.isidentifier() else _names(lhs))
    for text, _node in model.definitions.values():
        read |= _names(text)

    def follows_design(node: Mapping[str, Any]) -> bool:
        found, todo = set(), [node]
        while todo:
            item = todo.pop()
            if isinstance(item, Mapping):
                if item.get("kind") == "sym":
                    found.add(str(item.get("name")))
                todo.extend(item.values())
            elif isinstance(item, list):
                todo.extend(item)
        return bool(model.dependencies(found) & designs)

    return [(symbol, f"{symbol} = {text}") for symbol, (text, node) in model.definitions.items()
            if symbol in assumed and symbol not in read and node.get("kind") == "binary" and node.get("op") == "sub"
            and follows_design(node["lhs"]) and follows_design(node["rhs"])]


def _names(text: str) -> set[str]:
    try:
        return set(orchestration_rhs_symbols(text))
    except ValueError:
        return set()


def constant_quantities(cand: Any, names: Iterable[str]) -> set[str]:
    """Derived quantities that name design variables but evaluate to one number everywhere (the dependence cancels)."""
    model = _closed_only(build_box_model(cand))
    wanted = [n for n in names if n in model.definitions]
    if not wanted or not model.variables:
        return set()
    edge, interior = _box_points(len(model.variables), INTERIOR_SAMPLES)
    envs = [model.env(_to_values(model, u)) for u in (*edge, *interior)]
    found = set()
    for name in wanted:
        values = [e.get(name, math.nan) for e in envs]
        if (len(values) > 2 and all(map(math.isfinite, values))
                and max(values) - min(values) <= 1e-9 * max(map(abs, values))):
            found.add(name)
    return found


def operating_points(cand: Any, count: int = 3) -> list[dict[str, float]]:
    """Up to `count` evaluated designs for a reviewer: the best-margin one and the extremes of the first objective."""
    model = _closed_only(build_box_model(cand))
    if not model.variables:
        return []
    edge, interior = _box_points(len(model.variables), INTERIOR_SAMPLES)
    evals = [_evaluate(model, _to_values(model, u), {}) for u in interior]
    pool = [e for e in evals if e.feasible] or evals
    if not pool:
        return []
    picked = [max(pool, key=lambda e: e.min_margin)]
    for name in model.objectives:
        ranked = sorted((e for e in pool if math.isfinite(e.env.get(name, math.nan))), key=lambda e: e.env[name])
        for extreme in (ranked[:1] + ranked[-1:]):
            if len(picked) < count and all(extreme.values != p.values for p in picked):
                picked.append(extreme)
    names = [v.name for v in model.variables] + [s for s in model.order]
    return [{n: e.env[n] for n in dict.fromkeys(names) if math.isfinite(e.env.get(n, math.nan))} for e in picked]
