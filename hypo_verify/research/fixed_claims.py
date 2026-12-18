"""Advisory claim check for a model with fixed inputs (P1-8, option A2). It is NOT a verdict.

A model in which every input is a fixed number has nothing to search, so the 8-gate engine reports the run as inconclusive even
when the claim visibly contradicts the model. This module evaluates each prompt claim of such a sealed model with the engine's own
outward-rounded interval evaluator (`research.meaningfulness._iv`, the same trusted boundary the nontriviality audit uses) and
states what the enclosure shows:

* ``REFUTED``   the enclosure of ``lhs - rhs`` lies entirely on the violating side of the comparator;
* ``HOLDS``     it lies entirely on the satisfying side;
* ``UNDECIDED`` anything else (including the exact boundary, a non-finite enclosure, an unsupported construct).

It runs only after the verdict and the certificate are final, and nothing reads its output: no gate, certificate field, receipt or
verdict depends on it. A ``HOLDS`` is never a verification (a true claim has no counterexample to find) and a ``REFUTED`` is not
`VERIFIED_FALSIFICATION`; the report says so. Every failure becomes ``UNDECIDED`` with a reason; nothing here raises.

Scope, stated honestly. The check is about the SEALED model: its constants are the IEEE doubles the compiler wrote into the SciIR
(a decimal such as 0.4 is stored rounded). The enclosure is widened by a relative `SLACK` so that the decimal-to-double rounding of
those constants cannot flip a verdict, which makes the check conservative at a boundary, never optimistic.
"""
from __future__ import annotations

import json
import math
from typing import Any

from . import meaningfulness as m

CLAIM_CHECK_SCHEMA = "invar.fixed_claim_check.v1"
#: Relative widening of the enclosure of ``lhs - rhs`` (decimal constants are stored as doubles; see the module docstring).
SLACK = 1e-9
_NOTICE = ("Advisory only: this is a certified interval evaluation of the sealed model's fixed inputs, not an epistemic verdict. "
           "The run's verdict above is unchanged. A 'holds' is not a verification and a 'refuted' is not a verified falsification.")
_ROLE_FIXED = "CONSTANT"


def _walk(node: Any):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


def _fixed_model(ir: dict) -> tuple[dict[str, tuple[float, float]], dict[str, Any]] | str:
    """``(constant intervals, definitions)`` of a model with no free input, or the reason it is not one."""
    if ir.get("dynamics_or_residuals"):
        return "the model has dynamics or residuals"
    if any(n.get("kind") in ("rand", "rand_binomial") for n in _walk([ir.get("observables"), ir.get("let_bindings")])):
        return "the model has random draws"
    constants: dict[str, tuple[float, float]] = {}
    defined: dict[str, Any] = {}
    for item in (ir.get("let_bindings") or []):
        defined[str(item.get("name") or item.get("target"))] = item.get("expr")
    for obs in (ir.get("observables") or []):
        if obs.get("reduction") not in (None, "") or str(obs.get("semantics", "ASSIGN")) != "ASSIGN":
            return "an observable is a reduction over a trajectory"
        if obs["target"] in defined:
            return f"{obs['target']} is defined twice"
        defined[obs["target"]] = obs["expr"]
    for sym in ir.get("symbols", []):
        name = sym["name"]
        if name in defined:
            continue
        dom = sym.get("domain") or {}
        lo, hi = dom.get("lo"), dom.get("hi")
        if sym.get("role") != _ROLE_FIXED or lo is None or hi is None or float(lo) != float(hi):
            return f"{name} is not a fixed number"
        x = float(sym.get("initial_or_default", lo))
        if not math.isfinite(x):
            return f"{name} is not finite"
        constants[name] = (math.nextafter(x, -math.inf), math.nextafter(x, math.inf))  # one ulp each side
    return constants, defined


def _interval(expr_json: Any, names: set[str]) -> Any:
    from hypo_verify.ir.lower import _render_expr_to_python

    return m._parse(_render_expr_to_python(expr_json, names, for_ihcg=True))


def _solve(constants, defined, names):
    """Resolve every defined symbol to an interval, in dependency order."""
    box: dict[str, tuple[float, float]] = dict(constants)
    parsed = {name: _interval(expr, names) for name, expr in defined.items()}
    pending = dict(parsed)
    while pending:
        progressed = False
        for name, node in list(pending.items()):
            if not m._variables(node) <= set(box):
                continue
            iv = m._iv(node, box)
            if not (math.isfinite(iv.lo) and math.isfinite(iv.hi)):
                raise ValueError(f"{name} has a non-finite enclosure")
            box[name] = (float(iv.lo), float(iv.hi))
            del pending[name]
            progressed = True
        if not progressed:
            raise ValueError("circular or unresolved definitions: " + ", ".join(sorted(pending)))
    return box


def _decide(op: str, lo: float, hi: float) -> str:
    """Verdict of ``D op 0`` for every ``D`` in ``[lo, hi]`` (already widened). Fail closed at any boundary."""
    if op == ">=":
        return "HOLDS" if lo >= 0 else "REFUTED" if hi < 0 else "UNDECIDED"
    if op == ">":
        return "HOLDS" if lo > 0 else "REFUTED" if hi <= 0 else "UNDECIDED"
    if op == "<=":
        return "HOLDS" if hi <= 0 else "REFUTED" if lo > 0 else "UNDECIDED"
    if op == "<":
        return "HOLDS" if hi < 0 else "REFUTED" if lo >= 0 else "UNDECIDED"
    if op == "==":
        return "REFUTED" if lo > 0 or hi < 0 else "UNDECIDED"
    if op == "!=":
        return "HOLDS" if lo > 0 or hi < 0 else "UNDECIDED"
    return "UNDECIDED"


def collect_claim_check(sci_ir_json: str) -> dict | None:
    """Advisory check of the prompt claims of a fixed-input sealed model; ``None`` when the model is not one or has no claim."""
    try:
        ir = json.loads(sci_ir_json)
        claims = [o for o in (ir.get("obligations") or []) if str(o.get("epistemic_origin", "")) == "USER_PROMPT"]
        if not claims:
            return None
        fixed = _fixed_model(ir)
        if isinstance(fixed, str):
            return None
        constants, defined = fixed
        names = {s["name"] for s in ir.get("symbols", [])}
        try:
            box = _solve(constants, defined, names)
        except Exception as exc:  # noqa: BLE001 - reported per claim below, never raised
            return _result(ir, [dict(id=str(c.get("id", "claim")), text=str(c.get("source_text", "")), verdict="UNDECIDED",
                                     reason=f"{type(exc).__name__}: {str(exc)[:160]}") for c in claims], sci_ir_json)
        out = []
        for ob in claims:
            row = dict(id=str(ob.get("id", "claim")), text=str(ob.get("source_text", "")), comparator=str(ob.get("comparator", "")))
            try:
                from hypo_verify.ir.lower import _render_expr_to_python

                lhs = _render_expr_to_python(ob["lhs_expr"], names, for_ihcg=True)
                rhs = _render_expr_to_python(ob["rhs_expr"], names, for_ihcg=True)
                parts = {}
                for key, text in (("lhs", lhs), ("rhs", rhs), ("margin", f"({lhs}) - ({rhs})")):
                    iv = m._iv(m._parse(text), box)
                    if not (math.isfinite(iv.lo) and math.isfinite(iv.hi)):
                        raise ValueError(f"{key} has a non-finite enclosure")
                    parts[key] = (float(iv.lo), float(iv.hi))
                lo, hi = parts["margin"]
                pad = SLACK * max(1.0, abs(lo), abs(hi), abs(parts["lhs"][0]), abs(parts["lhs"][1]),
                                  abs(parts["rhs"][0]), abs(parts["rhs"][1]))
                row.update(verdict=_decide(row["comparator"], lo - pad, hi + pad), lhs=list(parts["lhs"]), rhs=list(parts["rhs"]),
                           margin=[lo, hi], slack=pad)
            except Exception as exc:  # noqa: BLE001
                row.update(verdict="UNDECIDED", reason=f"{type(exc).__name__}: {str(exc)[:160]}")
            out.append(row)
        return _result(ir, out, sci_ir_json)
    except Exception as exc:  # noqa: BLE001 - advisory: never raise into the run
        return {"schema": CLAIM_CHECK_SCHEMA, "advisory": True, "notice": _NOTICE, "error": type(exc).__name__, "claims": []}


def _result(ir: dict, claims: list[dict], sci_ir_json: str) -> dict:
    import blake3

    return {"schema": CLAIM_CHECK_SCHEMA, "advisory": True, "notice": _NOTICE, "claims": claims,
            "provenance": {"method": "interval-evaluation-outward-rounded", "trust_boundary": m.TRUST_BOUNDARY_VERSION,
                           "relative_slack": SLACK, "model_digest": blake3.blake3(sci_ir_json.encode("utf-8")).hexdigest()}}


def render_claim_check(check: dict | None) -> str:
    """Markdown section for the run report ('' when there is nothing to say)."""
    if not check:
        return ""
    lines = ["## Claim check (advisory, not a verdict)", "", str(check.get("notice") or _NOTICE), ""]
    if check.get("error"):
        lines.append(f"Claim check unavailable: `{check['error']}`.")
        return "\n".join(lines) + "\n"
    for c in check.get("claims", []):
        if "margin" in c:
            lines.append(f"- `{c['text']}`: **{c['verdict']}**; certified enclosure of the left side [{c['lhs'][0]:.9g}, {c['lhs'][1]:.9g}], "
                         f"right side [{c['rhs'][0]:.9g}, {c['rhs'][1]:.9g}], margin (lhs - rhs) [{c['margin'][0]:.6g}, {c['margin'][1]:.6g}].")
        else:
            lines.append(f"- `{c['text']}`: **{c['verdict']}** ({c.get('reason', 'no reason recorded')}).")
    prov = check.get("provenance") or {}
    if prov:
        lines.append(f"- method {prov['method']}, trust boundary `{prov['trust_boundary']}`, model digest `{prov['model_digest'][:16]}`.")
    return "\n".join(lines) + "\n"


def one_line_summary(check: dict) -> str:
    """One sentence for an error message: what the enclosure shows, labelled advisory."""
    parts = []
    for c in check.get("claims", []):
        if "margin" in c:
            parts.append(f"{c['text']}: {c['verdict']} (enclosure of the left side [{c['lhs'][0]:.9g}, {c['lhs'][1]:.9g}])")
        else:
            parts.append(f"{c['text']}: {c['verdict']}")
    return "advisory claim check, not a verdict: " + "; ".join(parts)


def enclosures(sci_ir_json: str) -> dict[str, tuple[float, float]] | None:
    """Certified enclosure of every symbol of a fixed-input sealed model, or ``None`` when the model is not one.

    Same evaluator and trust boundary as the claim check; the enclosure is of the SEALED model (its doubles), widened one ulp per
    constant and rounded outward at every operation. ``None`` (never a guess) for random, dynamic or swept models.
    """
    try:
        ir = json.loads(sci_ir_json)
        fixed = _fixed_model(ir)
        if isinstance(fixed, str):
            return None
        constants, defined = fixed
        return _solve(constants, defined, {s["name"] for s in ir.get("symbols", [])})
    except Exception:  # noqa: BLE001 - the caller labels the value unenclosed
        return None
