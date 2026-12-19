"""Deterministic text / numeric pre-normalizer (Layer 4, zero LLM, zero exec/eval/compile/sympify).

Model-written and engineer-written text arrives with presentation noise that must never reach a parser, a grounding check
or a log line: thousands-grouped numbers (`1,200`), an LHS inside an expression-only field (`sigma = a / b`), LaTeX / HTML
markup (`\\text{kg}`, `<sub>`). Every helper is pure and conservative: when the input does not match its narrow pattern it is
returned unchanged. `exact_decimal` / `exact_z3_real` encode a Python float as the decimal it prints as (`0.1` -> `1/10`)
instead of its binary64 expansion (`0.1000000000000000055...`), which would shift a razor-edge boundary by ~1e-17.
"""
from __future__ import annotations

import re
from fractions import Fraction
from typing import Any

__all__ = ["normalize_thousands", "strip_lhs", "strip_markup", "exact_decimal", "exact_z3_real", "normalize_expression_field"]

_THOUSANDS = re.compile(r"(?<![\d.,])(?<![A-Za-z0-9_][(\[])\d{1,3}(?:,\d{3})+(?:\.\d+)?(?!\d)(?!,\d)")
_ID = r"[A-Za-z_][A-Za-z0-9_]*(?:_\{[^{}]*\})?"


def normalize_thousands(text: str) -> str:
    """`1,200 N*m` -> `1200 N*m`; `110,000,000` -> `110000000`. A comma list (`1, 200`) or a call's argument list (`f(1,200)`) is not a grouped number: only a 1-3 digit head followed by 3-digit groups is merged."""
    if not text:
        return text
    return _THOUSANDS.sub(lambda m: m.group(0).replace(",", ""), text)


def strip_lhs(expression: str, target: str | None = None) -> str:
    """`sigma = a/b` -> `a/b` for an expression-only field. With `target`, only an LHS equal to it is stripped; without one
    any single identifier LHS is. A comparison (`<=`, `>=`, `==`, `!=`) or a second `=` is never an LHS and is left alone."""
    s = (expression or "").strip()
    m = re.fullmatch(rf"\s*({_ID})\s*(?<![<>=!])=(?!=)\s*(.+)", s, flags=re.S)
    if not m:
        return expression
    lhs, rhs = m.group(1), m.group(2).strip()
    if "=" in rhs.replace("<=", "").replace(">=", "").replace("==", "").replace("!=", ""):
        return expression
    if target is not None and lhs.replace(" ", "") != target.replace(" ", ""):
        return expression
    return rhs


_TAG = re.compile(r"</?(?:sub|sup|i|b|u|em|strong|span|br|p|div|code|tt|math|mi|mo|mn|msub|msup)\b(?:\s[^<>]*)?/?>", re.I)
_SUB = re.compile(r"_?<sub>(.*?)</sub>", re.I | re.S)
_SUP = re.compile(r"<sup>(.*?)</sup>", re.I | re.S)
_TEXTCMD = re.compile(r"\\(?:text|mathrm|mathit|mathbf|operatorname)\s*\{([^{}]*)\}")
_FRAC = re.compile(r"\\d?frac\s*\{([^{}]*)\}\s*\{([^{}]*)\}")
_LATEX_SPACE = re.compile(r"\\[,;:! ]|\\(?:quad|qquad)\b")
_MATH_DELIM = re.compile(r"\\\(|\\\)|\\\[|\\\]|(?<!\\)\$")
_CMD = re.compile(r"\\(cdot|times)\b")


def strip_markup(text: str) -> str:
    """Plain text of a string carrying LaTeX / HTML markup: `T_<sub>max</sub>` -> `T_max`, `\\text{kg}` -> `kg`,
    `<i>x</i>` -> `x`. Used for logs, search queries and grounding checks; never for an expression handed to the verifier."""
    if not text:
        return text
    t = _SUB.sub(lambda m: "_" + m.group(1), text)
    t = _SUP.sub(lambda m: "^" + m.group(1), t)
    t = _TAG.sub("", t)
    for _ in range(3):  # nested \text{\mathrm{..}}
        t = _TEXTCMD.sub(lambda m: m.group(1), t)
    t = _FRAC.sub(lambda m: f"({m.group(1)})/({m.group(2)})", t)
    t = _CMD.sub(lambda m: "*" if m.group(1) == "cdot" else "*", t)
    t = _LATEX_SPACE.sub(" ", t)
    t = _MATH_DELIM.sub("", t)
    if "\\" in text:  # braces are LaTeX group delimiters only when LaTeX commands were present
        t = t.replace("{", "").replace("}", "")
    return " ".join(t.split())


def normalize_expression_field(expression: str, target: str | None = None) -> str:
    """The expression-only field pipeline: markup -> thousands -> LHS."""
    return strip_lhs(normalize_thousands(strip_markup(expression)), target)


def exact_decimal(value: Any) -> Fraction:
    """The exact rational of the decimal the value PRINTS as: `0.1` -> 1/10 (not 3602879701896397/36028797018963968)."""
    if isinstance(value, Fraction):
        return value
    if isinstance(value, bool):
        raise TypeError("bool is not a number")
    if isinstance(value, int):
        return Fraction(value)
    return Fraction(repr(float(value)) if isinstance(value, float) else str(value))


def exact_z3_real(value: Any) -> Any:
    """`z3.RealVal` of the exact decimal value (never of the binary64 expansion)."""
    import z3  # lazy: the module stays importable where z3 is not needed

    f = exact_decimal(value)
    return z3.RealVal(f"{f.numerator}/{f.denominator}")
