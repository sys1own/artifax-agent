"""Zero-LLM widened re-certification of a parent's Mode B form over a Linked Revision's wider design box (Layer 4, pure).

A Linked Revision whose child TaskSpec widens a design-variable bound used to re-certify the parent's form over the PARENT box
and then spend several reasoning cycles extending the validity domain (the B2 coverage gap of v1.5; v1.5 V-T2 took 9 cycles and
0.146 USD). Here the parent's own form is instantiated over the CHILD box instead:

* every `searched` input that is a child design variable takes the child's interval when the child's interval is wider;
* a sweep form's single `<=` / `>=` envelope claim is re-derived from the parent's own formulas by a deterministic grid
  evaluation over the widened box (the claim is an envelope, so a safely larger / smaller bound is as good a claim);
* the ranges restated in the form's `source_quote` follow.

Nothing here is trusted: the result is only a PROPOSAL. The caller runs the zero-token dry compile and the real Falsum
verification, the full Level 1 - 4 consistency gate and the differential parity check, exactly as for the parent-box
form. A claim that is false on the wider box is falsified (never certified) and the caller falls back to the parent box, which
keeps the old PARTIAL_OVERLAP + B2 extension path. Invariant I6 is untouched: the child writes its own Vault run.
"""
from __future__ import annotations

import copy
import itertools
import math
import re
from typing import Any, Mapping

from ..composition.rhs_expr import RhsError, eval_rhs_ast, rhs_ast

__all__ = ["widen_form_to_child_box"]

_MAX_PROBES = 4096
_MARGIN = 0.25


def _num(text: Any) -> float | None:
    try:
        t = str(text).strip()
        if "/" in t:
            a, b = t.split("/", 1)
            return float(a) / float(b)
        v = float(t)
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    return v if math.isfinite(v) else None


def _g(x: float) -> str:
    return f"{x:.12g}"


def _rederive_bound(form: dict[str, Any]) -> bool:
    """Re-derive numeric bounds of a sweep form's envelope conditions over its (already widened) box.

    Returns False when the form has no re-derivable envelope conditions or formulas cannot be evaluated deterministically
    (the caller then keeps the parent's bounds and lets the verifier decide)."""
    conds = form.get("conditions") or []
    formulas = form.get("formulas") or []
    names = {str(f.get("name") or "") for f in formulas}
    target_conds = [c for c in conds if c.get("op") in ("<=", ">=", "<", ">") and str(c.get("lhs") or "") in names]
    if not target_conds:
        return False
    params: dict[str, float] = {"pi": math.pi, "e_euler": math.e}      # the builtin constants an expression may use
    for p in form.get("parameters") or []:
        v = _num(p.get("value"))
        if v is None:
            return False
        params[str(p.get("name"))] = v
    axes: list[tuple[str, list[float]]] = []
    for s in form.get("searched") or []:
        lo, hi = _num(s.get("low")), _num(s.get("high"))
        if lo is None or hi is None:
            return False
        pts = sorted({lo, hi, 0.5 * (lo + hi), 0.75 * lo + 0.25 * hi, 0.25 * lo + 0.75 * hi})
        axes.append((str(s.get("name")), pts))
    try:
        asts = [(str(f["name"]), rhs_ast(str(f["expr"]))) for f in formulas]
    except (RhsError, KeyError):
        return False
    by_lhs: dict[str, list[float]] = {str(c.get("lhs")): [] for c in target_conds}
    for combo in itertools.islice(itertools.product(*[pts for _, pts in axes]), _MAX_PROBES):
        env = dict(params)
        env.update({n: v for (n, _), v in zip(axes, combo)})
        for fname, ast in asts:
            try:
                env[fname] = eval_rhs_ast(ast, env)
            except (RhsError, ZeroDivisionError, ValueError, OverflowError):
                env[fname] = math.nan
        for lhs_name, bucket in by_lhs.items():
            v = env.get(lhs_name, math.nan)
            if math.isfinite(v):
                bucket.append(v)
    updated = False
    for cond in target_conds:
        values = by_lhs.get(str(cond.get("lhs")) or "", [])
        if not values:
            continue
        old = _num(cond.get("rhs"))
        op = cond["op"]
        if op in ("<=", "<"):
            top = max(values)
            new = top + _MARGIN * abs(top) + 1e-12 * max(1.0, abs(top))
            if old is not None:
                new = max(new, old)
        else:
            bot = min(values)
            new = bot - _MARGIN * abs(bot) - 1e-12 * max(1.0, abs(bot))
            if old is not None:
                new = min(new, old)
        text = f"{new:.6g}"
        ok = float(text) >= max(values) if op in ("<=", "<") else float(text) <= min(values)
        cond["rhs"] = text if ok else _g(new)
        updated = True
    return updated


def _restate_quote(form: dict[str, Any], changed: Mapping[str, tuple[float, float, float, float]]) -> None:
    """Rewrite `name in [old_lo, old_hi]` in the quote (and the old bound) to the widened ranges."""
    quote = form.get("source_quote")
    if not isinstance(quote, str):
        return
    for name, (old_lo, old_hi, new_lo, new_hi) in changed.items():
        pat = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(name)}\s*(?:in|\u2208)\s*[\[(]\s*([^,\]\)]+?)\s*,\s*([^\]\)]+?)\s*[\])]")
        quote = pat.sub(lambda m: f"{name} in [{_g(new_lo)}, {_g(new_hi)}]", quote, count=1)
    conds = form.get("conditions") or []
    if len(conds) == 1 and conds[0].get("rhs") is not None:
        quote = re.sub(r"(<=|>=|<|>)\s*[-+]?\d[\d.eE+-]*", lambda m: f"{m.group(1)} {conds[0]['rhs']}", quote, count=1)
    form["source_quote"] = quote


def widen_form_to_child_box(raw_form: Mapping[str, Any], child_dvs: Mapping[str, Any]) -> dict[str, Any] | None:
    """The parent's form over the child's wider design box, or None when the child's box is not wider on any searched input."""
    form = copy.deepcopy(dict(raw_form))
    searched = form.get("searched")
    if not isinstance(searched, list):
        return None
    changed: dict[str, tuple[float, float, float, float]] = {}
    for s in searched:
        name = str(s.get("name") or "")
        dv = child_dvs.get(name)
        lo, hi = _num(s.get("low")), _num(s.get("high"))
        if dv is None or lo is None or hi is None:
            continue
        c_lo, c_hi = float(dv.lo), float(dv.hi)
        if c_lo < lo or c_hi > hi:
            new_lo, new_hi = min(lo, c_lo), max(hi, c_hi)
            s["low"], s["high"] = _g(new_lo), _g(new_hi)
            changed[name] = (lo, hi, new_lo, new_hi)
    if not changed:
        return None
    if str(form.get("schema_version")) == "invar.form.sweep.v1":
        _rederive_bound(form)
    _restate_quote(form, changed)
    return form
