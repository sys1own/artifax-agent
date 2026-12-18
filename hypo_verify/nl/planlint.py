"""Deterministic Stage-1 plan linter: cheap structural checks run before any Stage-2 token is spent.

Findings are *advisory hints* appended to the Stage-2 user block and recorded in telemetry. They never change a verdict
and never invent values: an unbound sweep domain is reported so the model leaves it empty (fail closed to
`E_DOMAIN_UNBOUND` / clarification) instead of guessing a box.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from hypo_verify.ir.units import UnitError, parse_unit

_NUM = r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?"
_SWEEP_CUE = re.compile(
    r"\b(optimi[sz]e|optimal|maximi[sz]e|minimi[sz]e|sweep|scan|over all|for which value|at what value|find the (?:value|range|smallest|largest))\b",
    re.I)
_BRACKET = re.compile(rf"\[\s*{_NUM}\s*,\s*{_NUM}\s*\]|\bbetween\s+{_NUM}\b[^.]{{0,40}}\band\s+{_NUM}\b|\bfrom\s+{_NUM}\b[^.]{{0,40}}\bto\s+{_NUM}\b", re.I)
_UNSUPPORTED = (
    (re.compile(r"\b(settling time|rise time|overshoot|full width at half|fwhm|bandwidth)\b", re.I),
     "time-window / crossing functionals (settling time, rise time, overshoot, FWHM, bandwidth) are not certifiable yet"),
)
_ASSIGN = re.compile(rf"\b([A-Za-z][A-Za-z0-9_]*)\s*=\s*({_NUM})\s*([A-Za-z°µμΩ][A-Za-z0-9_°µμΩ/^*\-]*)")


@dataclass(frozen=True)
class PlanFinding:
    code: str
    message: str


def _dim_or_none(unit: str):
    try:
        return tuple(parse_unit(unit).dim)
    except (UnitError, ValueError):
        return None


def lint_plan(prompt: str, derivation: str = "") -> tuple[PlanFinding, ...]:
    out: list[PlanFinding] = []
    if _SWEEP_CUE.search(prompt) and not _BRACKET.search(prompt):
        out.append(PlanFinding(
            "UNBOUND_SWEEP_DOMAIN",
            "The question searches or optimises but states no numeric range for the swept quantity; leave its domain "
            "bounds empty rather than inventing a box."))
    text = f"{prompt}\n{derivation}"
    for rx, why in _UNSUPPORTED:
        m = rx.search(text)
        if m:
            out.append(PlanFinding("UNSUPPORTED_FUNCTIONAL", f"'{m.group(0)}': {why}."))
    seen: dict[str, tuple[str, tuple]] = {}
    for m in _ASSIGN.finditer(prompt):
        name, _, unit = m.group(1), m.group(2), m.group(3)
        dim = _dim_or_none(unit)
        if dim is None:
            continue
        if name in seen and seen[name][1] != dim:
            out.append(PlanFinding(
                "DIMENSIONAL_CONTRADICTION",
                f"'{name}' is given in incompatible units ('{seen[name][0]}' vs '{unit}') in the prompt."))
        seen.setdefault(name, (unit, dim))
    return tuple(out)


def render_findings(findings: tuple[PlanFinding, ...]) -> str:
    if not findings:
        return ""
    lines = "\n".join(f"- [{f.code}] {f.message}" for f in findings)
    return f"\n\nPLAN CHECKS (deterministic, advisory; never fabricate to satisfy them):\n{lines}\n"
