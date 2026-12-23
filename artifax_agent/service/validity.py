"""Declared validity ranges of empirical laws against the design box (presentation metadata, zero LLM).

A law states its range in its own description, e.g. "valid for Re >= 1e4". The named quantity is evaluated over the
locked box through the locked laws; leaving the range, or an assumed correlation that declares none, is disclosed.
Nothing here touches the sealed TaskSpec, a certificate or a verdict.
"""
from __future__ import annotations

import itertools
import json
import math
import re
from pathlib import Path
from typing import Any, Iterable

from . import ART
from .box_feasibility import build_box_model

__all__ = ["FILE", "declared_ranges", "validity_notes", "write_validity_notes"]

FILE = "validity.json"
_NUM = r"(\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)"
_SYM = r"([A-Za-z_][A-Za-z0-9_]*)"
_STATEMENT_RE = re.compile(r"(?i)\b(?:valid(?:ity)?|applicable|applies)\b((?:[^;.]|\.(?=\d))*)")
_BETWEEN_RE = re.compile(rf"{_NUM}\s*(?:<=?|≤)\s*{_SYM}\s*(?:<=?|≤)\s*{_NUM}")
_INSIDE_RE = re.compile(rf"{_SYM}\s+(?:in|∈)\s*\[\s*{_NUM}\s*,\s*{_NUM}\s*\]")
_ONE_SIDED_RE = re.compile(rf"{_SYM}\s*(>=?|≥|<=?|≤)\s*{_NUM}")
# an exponent that is no multiple of one half (Re^0.8, Pr^0.4) marks a fitted correlation
_FITTED_RE = re.compile(r"(?:\^|\*\*)\s*\(?\s*-?(\d*\.\d+)")


def declared_ranges(description: str) -> list[tuple[str, float, float]]:
    """(quantity, low, high) for every range a law's description declares itself valid over."""
    out: list[tuple[str, float, float]] = []
    for found in _STATEMENT_RE.finditer(re.sub(r"(?<=\d),(?=\d{3}\b)", "", description or "")):
        text = found.group(1)
        for pattern, build in ((_BETWEEN_RE, lambda m: (m[2], float(m[1]), float(m[3]))),
                               (_INSIDE_RE, lambda m: (m[1], float(m[2]), float(m[3]))),
                               (_ONE_SIDED_RE, lambda m: (m[1], float(m[3]), math.inf) if m[2][0] in ">≥"
                                else (m[1], -math.inf, float(m[3])))):
            out += [build(m) for m in pattern.finditer(text)]
            text = pattern.sub(" ", text)
    return out


def _span(spec: Any, symbol: str) -> tuple[float, float] | None:
    """(min, max) of a quantity over the corners and a grid of the locked box, or None when it cannot be computed."""
    model = build_box_model(spec)
    if not model.variables:
        return None
    levels = 9 if len(model.variables) <= 3 else 5 if len(model.variables) <= 6 else 2
    axes = [[v.lo + (v.hi - v.lo) * i / (levels - 1) for i in range(levels)] for v in model.variables[:14]]
    rest = [(v.lo + v.hi) / 2 for v in model.variables[14:]]
    values = [x for x in (model.env([*point, *rest]).get(symbol, math.nan) for point in itertools.product(*axes))
              if math.isfinite(x)]
    return (min(values), max(values)) if values else None


def validity_notes(spec: Any, assumed: Iterable[str] = ()) -> list[str]:
    """One line per declared range the box leaves, and per AI-assumed fitted correlation that declares none."""
    assumed, out = set(assumed), []
    for law in getattr(spec, "governing_equations", ()) or ():
        lhs, rhs = law.lhs_expr.strip(), law.rhs_expr
        ranges = declared_ranges(law.description)
        for symbol, low, high in ranges:
            stated = (f"{symbol} >= {low:g}" if high == math.inf else f"{symbol} <= {high:g}" if low == -math.inf
                      else f"{low:g} <= {symbol} <= {high:g}")
            span = _span(spec, symbol)
            if span is None:
                out.append(f"{lhs}: declared validity {stated} could not be checked over the design box (unverified)")
            elif span[0] < low * (1 - 1e-9) or span[1] > high * (1 + 1e-9):
                out.append(f"{lhs}: declared valid for {stated}, but {symbol} spans [{span[0]:.3g}, {span[1]:.3g}] over "
                           "the design box; results outside the range are unverified")
        if not ranges and lhs in assumed and any(float(x) % 0.5 for x in _FITTED_RE.findall(rhs)):
            out.append(f"{lhs}: assumed empirical correlation with no declared validity range (unverified)")
    return out[:12]


def write_validity_notes(ws: Path, spec: Any, assumed: Iterable[str] = ()) -> None:
    try:
        notes = validity_notes(spec, assumed)
        if notes:
            (Path(ws) / ART / FILE).write_text(json.dumps(notes, indent=1), encoding="utf-8")
    except Exception:  # noqa: BLE001 - disclosure only: it must never block the run
        pass
