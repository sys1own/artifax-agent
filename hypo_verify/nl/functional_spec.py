"""Functional specification algebra: an observable (``target``) x a temporal reduction (``op`` + optional window).

A trajectory functional has two orthogonal parts:

* the *observable*: the named symbol the functional reduces (a state, or any derived algebraic observable of states);
* the *temporal reduction*: either a **point** reduction (``final``: the value at the end of the integrated horizon) or an
  **interval** reduction (``max`` / ``min`` / ``peak_abs`` over the horizon or a closed in-horizon window ``[lo, hi]``, ``lo < hi``).

This module is the single authority for (a) canonicalizing redundant windows (a degenerate ``[t, t]`` window at the horizon
end *is* the final value) and (b) validating what is left, with the **wire field names** (``window_low`` / ``window_high``)
and a structured error taxonomy:

* ``E_INVALID_FUNCTIONAL_WINDOW`` / ``E_INVALID_FUNCTIONAL_SPEC``: a malformed, repairable specification;
* ``E_UNSUPPORTED_FUNCTIONAL``: a true capability boundary (``period``; a point value strictly before the horizon end),
  which no field edit can repair.
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
import math

from hypo_verify.nl.contracts import IntentFunctional

POINT_OPS = frozenset({"final"})
INTERVAL_OPS = frozenset({"max", "min", "peak_abs"})
#: Fields of a functional as they exist on the wire (the only names a diagnostic may advertise to a repairer).
WIRE_FIELDS: tuple[str, ...] = tuple(IntentFunctional.model_fields)
#: Fields a repair is allowed to edit on an existing functional (``id`` is its identity).
REPAIRABLE_FIELDS: tuple[str, ...] = tuple(f for f in WIRE_FIELDS if f != "id")

REPAIRABLE_CODES = frozenset({"E_INVALID_FUNCTIONAL_WINDOW", "E_INVALID_FUNCTIONAL_SPEC"})
CAPABILITY_CODES = frozenset({"E_UNSUPPORTED_FUNCTIONAL"})


@dataclass(frozen=True)
class FunctionalProblem:
    code: str
    message: str
    options: tuple[str, ...] = ()


def _frac(text: str) -> Fraction:
    return Fraction(text.strip())


def _fmt(x: Fraction) -> str:
    return str(float(x)) if x.denominator != 1 else str(x.numerator)


def _window_fractions(fn: IntentFunctional) -> tuple[Fraction, Fraction] | None:
    """``(lo, hi)`` of a fully-given, exactly numeric window; ``None`` when absent or not parseable."""
    try:
        return _frac(fn.window_low), _frac(fn.window_high)
    except (ValueError, ZeroDivisionError):
        return None


def canonicalize_functional(fn: IntentFunctional, horizon: tuple[str, str]) -> tuple[IntentFunctional, str | None]:
    """Remove a window that only restates a point at the horizon end. Returns ``(functional, note | None)``.

    * ``final`` over ``[lo, hi]`` with ``hi == horizon_high``: the final value *is* the value at ``hi``; the window is dropped.
    * ``max`` / ``min`` over a degenerate ``[t, t]`` with ``t == horizon_high``: the extremum of a single point is that point's
      value, i.e. ``final``; the op is rewritten and the window dropped.

    Nothing else is touched (a ``[t, t]`` window elsewhere stays and is reported by :func:`check_functional`).
    """
    if not (fn.window_low.strip() and fn.window_high.strip()):
        return fn, None
    win = _window_fractions(fn)
    try:
        h_hi = _frac(horizon[1])
    except (ValueError, ZeroDivisionError):
        return fn, None
    if win is None:
        return fn, None
    lo, hi = win
    if fn.op == "final" and hi == h_hi and lo <= hi:
        return (fn.model_copy(update={"window_low": "", "window_high": ""}),
                f"functional_window_dropped:{fn.id}:final value is the value at t={_fmt(hi)}, the horizon end")
    if fn.op in ("max", "min") and lo == hi == h_hi:
        return (fn.model_copy(update={"op": "final", "window_low": "", "window_high": ""}),
                f"functional_point_window_to_final:{fn.id}:{fn.op} over [{_fmt(lo)},{_fmt(hi)}] is the value at t={_fmt(hi)}")
    return fn, None


def parse_horizon(low: str, high: str) -> tuple[float, float]:
    """The integrated horizon exactly as lowering reads it (blank ends default to ``[0, 10]``)."""
    try:
        return (float(_frac(low)) if low.strip() else 0.0, float(_frac(high)) if high.strip() else 10.0)
    except (ValueError, ZeroDivisionError):
        return 0.0, 10.0


def plan_point_horizon(functionals: list[IntentFunctional], horizon_low: str, horizon_high: str) -> tuple[str, str] | None:
    """A point query at ``t0`` before the horizon end (``max``/``min``/``final`` over ``[t0, t0]``) is a terminal-horizon query.

    Returns ``(new_horizon_high_text, note)`` when integrating to ``t0`` answers every functional exactly: all degenerate
    windows sit at the same ``t0``, every other functional's window ends at or before ``t0``, and none reduces the whole
    horizon (which would silently change meaning). Otherwise ``None`` and :func:`check_functional` reports the query.
    """
    h_lo, h_hi = parse_horizon(horizon_low, horizon_high)
    points: dict[Fraction, str] = {}
    for fn in functionals:
        win = _window_fractions(fn) if (fn.window_low.strip() and fn.window_high.strip()) else None
        if win is not None and win[0] == win[1] and fn.op in ("max", "min", "final"):
            points.setdefault(win[1], fn.window_high.strip())
    if len(points) != 1:
        return None
    t0, t0_text = next(iter(points.items()))
    if not (h_lo < float(t0) < h_hi):
        return None
    for fn in functionals:
        win = _window_fractions(fn) if (fn.window_low.strip() and fn.window_high.strip()) else None
        if fn.op == "period" or win is None or win[1] > t0 or (win[0] == win[1] and win[0] != t0):
            return None
    return t0_text, f"functional_point_query_horizon:horizon_high {horizon_high.strip() or '10'}->{t0_text} (every functional is a query at t={t0_text})"


def check_functional(fn: IntentFunctional, horizon: tuple[float, float], independent_var: str) -> FunctionalProblem | None:
    """Validate one (already canonicalized) functional; ``None`` means lowerable."""
    fid, lo_t, hi_t = fn.id, fn.window_low.strip(), fn.window_high.strip()
    f = f"functionals:{fid}"
    h_lo, h_hi = horizon
    whole = f"clear both: set {f}.window_low and {f}.window_high to '' (whole horizon [{h_lo}, {h_hi}])"
    if fn.op == "period":
        return FunctionalProblem(
            "E_UNSUPPORTED_FUNCTIONAL",
            f"Functional {fid!r} (op=period) is not supported: the period functional is not a lowerable trajectory reduction.",
            ("min", "max", "peak_abs", "final"))
    if not lo_t and not hi_t:
        return None
    given = f"window_low={lo_t!r}, window_high={hi_t!r}"
    if not lo_t or not hi_t:
        return FunctionalProblem(
            "E_INVALID_FUNCTIONAL_WINDOW",
            f"Functional {fid!r} (op={fn.op}) has {given}: a window needs both window_low and window_high, or neither.",
            (f"set {f}.window_low and {f}.window_high to numerals with window_low < window_high inside [{h_lo}, {h_hi}]", whole))
    win = _window_fractions(fn)
    if win is None:
        return FunctionalProblem(
            "E_INVALID_FUNCTIONAL_WINDOW",
            f"Functional {fid!r} (op={fn.op}) has {given}: window_low and window_high must be exact numerals.",
            (f"set {f}.window_low and {f}.window_high to numerals", whole))
    lo, hi = float(win[0]), float(win[1])
    if not (math.isfinite(lo) and math.isfinite(hi)):
        return FunctionalProblem("E_INVALID_FUNCTIONAL_WINDOW",
                                 f"Functional {fid!r} (op={fn.op}) has a non-finite window ({given}).", (whole,))
    if fn.op in POINT_OPS:
        if lo <= hi and hi == h_hi:
            return None  # redundant: the final value is the value at the horizon end (the window is ignored when lowering)
        if lo > hi:
            return FunctionalProblem(
                "E_INVALID_FUNCTIONAL_WINDOW",
                f"Functional {fid!r} (op=final) has {given}: window_low must not exceed window_high.", (whole,))
        return FunctionalProblem(
            "E_UNSUPPORTED_FUNCTIONAL",
            f"Functional {fid!r} (op=final) carries {given}, which asks for a value at t={hi:g}, strictly before the "
            f"integrated horizon end t={h_hi:g}; a point evaluation before the horizon end (eval_at) is not supported.",
            ("end the horizon at that time (root horizon_high), or reduce over an interval with max, min or peak_abs",))
    if not lo < hi:
        options = [f"set {f}.window_low < {f}.window_high inside [{h_lo:g}, {h_hi:g}]", whole]
        if hi == h_hi:  # a single time at the horizon end is exactly the final value
            options.insert(0, f"t={hi:g} is the horizon end: set {f}.op to 'final' and {f}.window_low, {f}.window_high to ''")
        return FunctionalProblem(
            "E_INVALID_FUNCTIONAL_WINDOW",
            f"Functional {fid!r} (op={fn.op}) has {given}: an interval reduction needs window_low < window_high.",
            tuple(options))
    if lo < h_lo or hi > h_hi:
        return FunctionalProblem(
            "E_INVALID_FUNCTIONAL_WINDOW",
            f"Functional {fid!r} (op={fn.op}) has window [{lo:g}, {hi:g}] outside the horizon [{h_lo:g}, {h_hi:g}].",
            (f"set {f}.window_low >= {h_lo:g} and {f}.window_high <= {h_hi:g}", whole))
    if not independent_var.strip():
        return FunctionalProblem(
            "E_INVALID_FUNCTIONAL_SPEC",
            f"Functional {fid!r} (op={fn.op}) has a time window but the blueprint declares no independent_var.",
            ("set root independent_var to the time symbol", whole))
    return None
