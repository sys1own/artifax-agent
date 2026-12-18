"""Fold `global_min(...)` / `global_max(...)` written inside equations into first-class functionals (dict level, deterministic).

Stage 2 is told that a global extremum is a functional read by claims, yet it sometimes writes the extremum as an equation
(`L_min = global_min(L_loss, r in [1.5, 12])`) or inside one (`ratio = L_loss / global_min(L_loss)`), which no equation
grammar can carry. The call names its target and its box; this module moves exactly that information into the
`functionals` list the certified extremum binder already consumes. It only restructures what the model wrote:

* a top-level `X = global_min(T, box)` becomes the functional `X` and the pseudo-equation (and the bare quantity `X`) is dropped;
* an embedded call is hoisted to a synthetic functional whose name replaces the call in the right-hand side;
* claims are never read or written, so the Claim Lock is untouched.

Fail closed: a box is never invented (it is taken from the call, or from the stated sweep ranges when the call names none;
without either the equation is left as written and is rejected later), a nested extremum or a functional of the same name
with a different definition raises, and nothing that is not exactly an extremum call is rewritten.
"""
from __future__ import annotations

import re
from fractions import Fraction
from typing import Any

_CALL = re.compile(r"(?<![A-Za-z0-9_])(global_min|global_max)\s*\(")
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_IN_BOX = re.compile(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s+in\s+\[\s*(.+?)\s*,\s*(.+?)\s*\]\s*", re.S)
_VALUE_ROLES = ("derived", "observable", "output_metric")


class ExtremumFoldError(ValueError):
    """The extremum call cannot be folded without guessing; the payload is rejected rather than rewritten."""


def _matching(text: str, open_at: int) -> int:
    depth = 0
    for i in range(open_at, len(text)):
        if text[i] in "([":
            depth += 1
        elif text[i] in ")]":
            depth -= 1
            if depth == 0:
                return i
    raise ExtremumFoldError("E_EXTREMUM_CALL_UNBALANCED: unbalanced parentheses in a global extremum call")


def _split_top(text: str) -> list[str]:
    parts, depth, start = [], 0, 0
    for i, ch in enumerate(text):
        depth += (ch in "([") - (ch in ")]")
        if ch == "," and depth == 0:
            parts.append(text[start:i].strip())
            start = i + 1
    parts.append(text[start:].strip())
    return parts


def _number(text: str) -> Fraction | None:
    try:
        return Fraction(text.strip())
    except (ValueError, ZeroDivisionError):
        return None


def _call_box(args: list[str], declared: set[str]) -> list[tuple[str, str, str]] | None:
    """`r in [a, b]` entries or `r, a, b` triples, every bound an exact numeral and every symbol declared; None otherwise."""
    boxes: list[tuple[str, str, str]] = []
    if all(_IN_BOX.fullmatch(a) for a in args):
        boxes = [(m[1], m[2].strip(), m[3].strip()) for m in map(_IN_BOX.fullmatch, args)]  # type: ignore[index]
    elif len(args) % 3 == 0:
        boxes = [(args[i], args[i + 1], args[i + 2]) for i in range(0, len(args), 3)]
    else:
        return None
    ok = all(_IDENT.fullmatch(s) and s in declared and _number(lo) is not None and _number(hi) is not None
             and _number(lo) < _number(hi) for s, lo, hi in boxes)
    return boxes if ok and len({s for s, _, _ in boxes}) == len(boxes) else None


def _stated_box(quantities: list[dict[str, Any]]) -> list[tuple[str, str, str]] | None:
    """The ranges the model itself declared on its swept quantities; None when there is no complete, numeric range."""
    swept = [q for q in quantities if q.get("role") == "sweep_param"]
    boxes = [(str(q.get("name")), str(q.get("domain_low", "")), str(q.get("domain_high", ""))) for q in swept]
    if not boxes or any(_number(lo) is None or _number(hi) is None or not _number(lo) < _number(hi) for _, lo, hi in boxes):
        return None
    return boxes


def _signature(op: str, target: str, box: list[tuple[str, str, str]]) -> tuple:
    return (op, target, tuple(sorted((s, _number(lo), _number(hi)) for s, lo, hi in box)))


def _functional_signature(f: dict[str, Any]) -> tuple:
    box = [(str(b.get("symbol")), str(b.get("low")), str(b.get("high"))) for b in f.get("box", []) if isinstance(b, dict)]
    return (f.get("op"), str(f.get("target", "")).strip(), tuple(sorted((s, _number(lo), _number(hi)) for s, lo, hi in box)))


def fold_extremum_equations(data: Any) -> Any:
    """Return `data` (an `IntentCore` payload) with extremum calls moved out of equations; `data` itself when there are none."""
    if not isinstance(data, dict) or not isinstance(data.get("equations"), list) or not isinstance(data.get("quantities"), list):
        return data
    equations = [e for e in data["equations"] if isinstance(e, dict)]
    if not any(_CALL.search(str(e.get("rhs", ""))) for e in equations):
        return data
    quantities = [dict(q) for q in data["quantities"] if isinstance(q, dict)]
    functionals = [dict(f) for f in (data.get("functionals") or []) if isinstance(f, dict)]
    declared = {str(q.get("name")) for q in quantities}
    taken = declared | {str(f.get("name")) for f in functionals} | {str(e.get("lhs", "")).strip() for e in equations}
    synthetic: dict[tuple, str] = {}
    out_equations: list[dict[str, Any]] = []
    dropped_quantities: set[str] = set()
    changed = False

    def define(name: str, op: str, target: str, box: list[tuple[str, str, str]]) -> bool:
        """Register the functional; True when it is new, False when an identical one already carries that name."""
        for f in functionals:
            if f.get("name") == name:
                if _functional_signature(f) != _signature(op, target, box):
                    raise ExtremumFoldError(
                        f"E_CONFLICTING_EXTREMUM: {name!r} is already a functional with a different definition than the equation")
                return False
        functionals.append(dict(name=name, op=op, target=target, window_low="", window_high="",
                                box=[dict(symbol=s, low=lo, high=hi) for s, lo, hi in box], level=""))
        return True

    for eq in data["equations"]:
        rhs = str(eq.get("rhs", "")) if isinstance(eq, dict) else ""
        if not isinstance(eq, dict) or not _CALL.search(rhs):
            out_equations.append(eq)
            continue
        text, parsed, cursor = rhs, [], 0
        for m in _CALL.finditer(rhs):
            if m.start() < cursor:
                continue  # inside an earlier call: rejected below as nested
            end = _matching(rhs, m.end() - 1)
            inner = rhs[m.end():end]
            if _CALL.search(inner):
                raise ExtremumFoldError("E_NESTED_EXTREMUM: a global extremum may not be taken of another extremum")
            parsed.append((m.start(), end + 1, m[1], _split_top(inner)))
            cursor = end + 1
        folded: list[tuple[int, int, str, str, list[tuple[str, str, str]]]] = []
        for start, stop, call, args in parsed:
            target = args[0]
            box = _call_box(args[1:], declared) if len(args) > 1 else _stated_box(quantities)
            if not _IDENT.fullmatch(target) or target not in declared or not box:
                break  # not exactly an extremum of a declared quantity over a stated box: leave the equation as written
            folded.append((start, stop, "global_min" if call == "global_min" else "global_max", target, box))
        else:
            lhs = str(eq.get("lhs", "")).strip()
            whole = len(folded) == 1 and folded[0][0] == len(rhs) - len(rhs.lstrip()) and folded[0][1] == len(rhs.rstrip())
            plain = eq.get("form") == "algebraic_explicit" and not str(eq.get("guard", "")).strip() and not str(eq.get("solve_for", "")).strip()
            if whole and plain and _IDENT.fullmatch(lhs):
                q = next((q for q in quantities if q.get("name") == lhs), None)
                if q is None or (q.get("role") in _VALUE_ROLES and not str(q.get("value_expr", "")).strip()):
                    _, _, op, target, box = folded[0]
                    define(lhs, op, target, box)
                    if q is not None:
                        dropped_quantities.add(lhs)
                    changed = True
                    continue  # the pseudo-equation is dropped: the functional is its definition
            else:
                for start, stop, op, target, box in reversed(folded):
                    key = _signature(op, target, box)
                    name = synthetic.get(key)
                    if name is None:
                        base = f"{target}_{op}"
                        name, n = base, 1
                        while name in taken:
                            n += 1
                            name = f"{base}_{n}"
                        taken.add(name)
                        synthetic[key] = name
                        define(name, op, target, box)
                    text = text[:start] + name + text[stop:]
                changed = True
                out_equations.append({**eq, "rhs": text})
                continue
        out_equations.append(eq)
    if not changed:
        return data
    kept = [q for q in data["quantities"] if not (isinstance(q, dict) and q.get("name") in dropped_quantities)]
    return {**data, "equations": out_equations, "quantities": kept, "functionals": functionals}
