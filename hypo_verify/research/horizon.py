"""Time-horizon reconciliation for temporal sealed blueprints (kept deliberately small)."""

from __future__ import annotations

import copy
import math
import re
from typing import Any, Dict, List, Tuple


TEMPORAL_KINDS = frozenset({
    "ODE_RHS",
    "TRAJECTORY_MAX",
    "TRAJECTORY_MIN",
    "TRAJECTORY_FINAL",
    "TRAJECTORY_PEAK_ABS",
    "TRAJECTORY_PERIOD",
})


def _kernel_reads_dt(code: str) -> bool:
    """Return True if `simulation_step` reads its second parameter (`dt`). Empty/unparseable code => True."""
    import ast as _ast
    if not code or not code.strip():
        return True
    try:
        tree = _ast.parse(code)
    except SyntaxError:
        return True
    for node in _ast.walk(tree):
        if isinstance(node, _ast.FunctionDef) and node.name == "simulation_step":
            args = [a.arg for a in node.args.args]
            if len(args) < 2:
                return False
            dt_name = args[1]
            for child in _ast.walk(node):
                if isinstance(child, _ast.Name) and child.id == dt_name and isinstance(child.ctx, _ast.Load):
                    return True
            return False
    return False


def program_has_temporal_equations(bp: Dict[str, Any]) -> bool:
    """True iff the blueprint models a temporal evolution (ODE/PDE or trajectory functional)."""
    pack = bp.get("ihcg_evidence") or {}
    if isinstance(pack, dict):
        equations = (pack.get("evidence") or {}).get("equations") or {}
        if isinstance(equations, dict) and equations:
            return (
                any((e or {}).get("kind") in TEMPORAL_KINDS for e in equations.values() if isinstance(e, dict))
                or pack.get("archetype") == "ODE_PDE"
            )
    return _kernel_reads_dt(str(bp.get("unified_module_code") or bp.get("code_template") or ""))


_HORIZON_FACTORS = {
    "s": 1.0, "sec": 1.0, "secs": 1.0, "second": 1.0, "seconds": 1.0,
    "min": 60.0, "mins": 60.0, "minute": 60.0, "minutes": 60.0,
    "h": 3600.0, "hr": 3600.0, "hrs": 3600.0, "hour": 3600.0, "hours": 3600.0,
    "d": 86400.0, "day": 86400.0, "days": 86400.0,
    "wk": 604800.0, "week": 604800.0, "weeks": 604800.0,
    "mo": 2629746.0, "month": 2629746.0, "months": 2629746.0,
    "quarter": 7889238.0, "quarters": 7889238.0,
    "yr": 3.15576e7, "yrs": 3.15576e7, "year": 3.15576e7, "years": 3.15576e7,
}
_HORIZON_RE = re.compile(
    r"(?:over|for|across|during|until|horizon(?:\s+of)?|duration(?:\s+of)?|simulate)\s+"
    r"(?:a\s+|the\s+)?(\d+(?:\.\d+)?)[\s-]*"
    r"(s|secs?|seconds?|minutes?|mins?|hours?|hrs?|days?|weeks?|months?|mo|quarters?|years?|yrs?)\b",
    re.I,
)
_UNIT_DIVISOR_HINTS = {
    60.0: ("60.0", "/ 60", "/60"),
    3600.0: ("3600",),
    86400.0: ("86400",),
    604800.0: ("604800",),
    2629746.0: ("2629746", "86400"),
    7889238.0: ("7889238", "86400"),
    3.15576e7: ("3.15576e7", "31557600", "31536000", "3.1536e7", "86400"),
}


def _reconcile_time_horizon(
    bp_dict: Dict[str, Any],
    question: str,
    evidence: Any = None,
) -> Dict[str, Any]:
    """Ensure ``dt * steps`` uses the same time unit as the kernel's rate constants."""
    if not isinstance(bp_dict, dict) or not question:
        return bp_dict
    if not program_has_temporal_equations(bp_dict):
        return bp_dict
    matches = _HORIZON_RE.findall(question)
    if not matches:
        return bp_dict
    horizons: List[Tuple[float, float]] = []
    for val_s, unit_s in matches:
        try:
            raw_v = float(val_s)
        except ValueError:
            continue
        fac = _HORIZON_FACTORS.get(unit_s.lower())
        if fac and raw_v > 0.0:
            horizons.append((raw_v, fac))
    if not horizons:
        return bp_dict
    # Use the longest physical horizon specified in the prompt.
    raw_val, unit_factor = max(horizons, key=lambda pair: pair[0] * pair[1])
    code = str(bp_dict.get("code_template") or "")
    has_si_rate_conv = any(tok in code for tok in _UNIT_DIVISOR_HINTS.get(unit_factor, ()))
    if not has_si_rate_conv and evidence is not None:
        for p in (getattr(evidence, "parameters", None) or {}).values():
            if getattr(p, "si_unit", "") in ("1/s", "mol/(m^3*s)", "kg/s") and getattr(p, "raw_unit", "") != getattr(p, "si_unit", ""):
                has_si_rate_conv = True
                break
    out = copy.deepcopy(bp_dict)
    for c in out.get("contracts") or []:
        if not isinstance(c, dict):
            continue
        try:
            dt = float(c.get("dt", 0.0))
            steps = int(c.get("steps", 0))
        except (TypeError, ValueError):
            continue
        if dt <= 0.0 or steps <= 0:
            continue
        sim_t = dt * steps
        schedule = (((bp_dict.get("ihcg_evidence") or {}).get("evidence") or {}).get("forcing_schedule"))
        if schedule:
            if not math.isclose(sim_t, raw_val * unit_factor, rel_tol=1e-12):
                raise ValueError("SEGMENT_GRID_UNALIGNED: compiler forcing horizon does not match the requested duration")
            continue
        # Only rescale when dt * steps matches the raw (unconverted) prompt horizon
        # while the kernel itself uses SI 1/s rates (off by ~unit_factor).
        if 0.5 * raw_val <= sim_t <= 2.0 * raw_val and unit_factor >= 60.0:
            c["dt"] = min(1e8, dt * unit_factor)
        target = raw_val * unit_factor
        dt = float(c['dt'])
        steps = max(1, int(math.ceil(target / dt)))
        if steps > 100000:
            raise ValueError('SCIENTIFIC_INTEGRITY: requested horizon exceeds the step budget at the chosen dt')
        c['steps'] = steps
        c['dt'] = target / steps
    return out
