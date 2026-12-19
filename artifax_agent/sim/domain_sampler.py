"""Interior-domain sampler and scale-invariant numerics (Layer 2, zero LLM, zero exec/eval).

A synthetic probe must never be a boundary or a tie that a valid law legitimately excludes: `[0.0]*N` divides by zero in
`k_1 / (k_1 - k_2)`, `[1.0]*N` makes `ln(1 - x)` a pole, and a vector with `x_i == x_j` zeroes any `a / (x_i - x_j)`.
`interior_points` is the shared deterministic generator of strictly interior, tie-free points (SplitMix64-stratified);
`scaled_error` / `scale_invariant_close` compare values by their own magnitude so a 1e-24 model is not trivially "equal"
(an absolute floor of 1 hides every error below it) and a 1e11 model is not held to an absolute tolerance.
"""
from __future__ import annotations

import math
from typing import Iterable, Sequence

__all__ = ["interior_points", "port_scale", "scaled_error", "scale_invariant_close"]

_MASK = (1 << 64) - 1
_MARGIN = 1e-3          # strata are shrunk by this fraction of the span away from each box edge
_TIE_RTOL = 1e-9        # two coordinates closer than this (relative) count as a tie
_TINY = 1e-300


class _Rng:
    """SplitMix64 (the same generator family as the simulator's optimizer); self-contained so any layer can use it."""

    def __init__(self, seed: int) -> None:
        self.state = int(seed) & _MASK

    def next_f64(self) -> float:
        self.state = (self.state + 0x9E3779B97F4A7C15) & _MASK
        z = self.state
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & _MASK
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & _MASK
        return ((z ^ (z >> 31)) >> 11) * (1.0 / 9007199254740992.0)


def _tied(a: float, b: float) -> bool:
    return abs(a - b) <= _TIE_RTOL * max(abs(a), abs(b), _TINY)


def interior_points(bounds: Sequence[tuple[float, float]], n: int = 32, seed: int = 0) -> list[list[float]]:
    """`n` deterministic points of the box `bounds`, each strictly inside it, never exactly 0.0 (unless the box is the single
    point 0.0) and never with two coordinates equal. Latin-hypercube strata per axis, so a narrow feasible region is still hit."""
    rng = _Rng(seed ^ 0x1D0517)
    cols: list[list[float]] = []
    for lo, hi in bounds:
        lo, hi = float(lo), float(hi)
        if hi < lo:
            lo, hi = hi, lo
        span = hi - lo
        if span == 0.0:
            cols.append([lo] * n)
            continue
        perm = list(range(n))
        for i in range(n - 1, 0, -1):
            j = int(rng.next_f64() * (i + 1))
            perm[i], perm[j] = perm[j], perm[i]
        col = []
        for k in range(n):
            u = (perm[k] + 0.5 * (1.0 + (rng.next_f64() - 0.5) * (1.0 - 2 * _MARGIN) * 0.999)) / n
            u = min(max(u, _MARGIN), 1.0 - _MARGIN)
            v = lo + u * span
            if v == 0.0:  # an exact zero is a degenerate probe of any ratio or logarithm
                v = lo + 0.5 * _MARGIN * span if lo == 0.0 else hi - 0.5 * _MARGIN * span
            col.append(v)
        cols.append(col)
    pts = [[c[k] for c in cols] for k in range(n)]
    for p in pts:  # break pairwise ties by moving the later coordinate inside its own box
        for j in range(1, len(p)):
            lo, hi = sorted((float(bounds[j][0]), float(bounds[j][1])))
            for i in range(j):
                if _tied(p[i], p[j]) and hi > lo:
                    step = 0.01 * (hi - lo)
                    p[j] = p[j] + step if p[j] + step < hi else p[j] - step
    return pts


def port_scale(values: Iterable[float | None]) -> float:
    """Characteristic magnitude of a port: the largest finite |value| (never 0, so it is always a safe divisor)."""
    m = 0.0
    for v in values:
        if v is not None and math.isfinite(float(v)):
            m = max(m, abs(float(v)))
    return m if m > 0.0 else _TINY


def scaled_error(a: float, b: float, scale: float | None = None) -> float:
    """|a - b| relative to the values' own magnitude. `scale` is the port's characteristic magnitude (see `port_scale`): it
    keeps a value that is near 0 only because of cancellation from reading as a huge relative error, without an absolute
    floor that would hide every difference of a micro-scale model."""
    a, b = float(a), float(b)
    if a == b:
        return 0.0
    if not (math.isfinite(a) and math.isfinite(b)):
        return math.inf
    ref = max(abs(a), abs(b))
    if scale is not None and scale > 0.0:
        ref = max(ref, 1e-6 * scale)
    return abs(a - b) / max(ref, _TINY)


def scale_invariant_close(a: float, b: float, rtol: float = 1e-9, scale: float | None = None) -> bool:
    return scaled_error(a, b, scale) <= rtol
