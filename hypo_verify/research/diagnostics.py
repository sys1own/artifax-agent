"""Grounding validator and failure-diagnostic helpers (unit-scaling detection, re-search queries)."""

from __future__ import annotations

import ast
import math
import re
from typing import Any, Dict, List, Optional

from ..schemas.research import ResearchBlueprint


def validate_blueprint_grounding(blueprint: ResearchBlueprint) -> List[str]:
    """Tier-0 Evidence-to-AST grounding validator (invoked before Sandbox_Execute).

    Returns a list of grounding warnings (empty = grounded). Never raises:
    warnings are surfaced as activity events and surfaced as activity events.
    """
    warnings: List[str] = []
    evidence = getattr(blueprint, "structured_evidence", None)
    constants = getattr(blueprint, "extracted_constants", None) or {}
    has_real_params = bool(constants) or bool(
        getattr(evidence, "parameters", None) if evidence is not None else {})
    # 1. Lazy uniform dummy initial states ([1.0, 1.0, ...] with real domain
    #    parameters available) are a grounding smell: the kernel never binds
    #    the extracted SI constants.
    for contract in blueprint.contracts or []:
        initial = list(getattr(contract, "initial_state", None) or [])
        if (has_real_params and len(initial) >= 4
                and all(abs(v - 1.0) < 1e-12 for v in initial)):
            warnings.append(
                f"contract {contract.contract_id}: initial_state is a lazy "
                "uniform dummy array while extracted_constants carries real "
                "domain parameters — seed physics-based initial conditions")
            break
    # 2. unified_module_code must define pure simulation_step and bind SI constants.
    code = blueprint.unified_module_code or blueprint.code_template or ""
    if code.strip():
        try:
            tree = ast.parse(code)
            has_step = any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                           and n.name == "simulation_step" for n in ast.walk(tree))
            if not has_step:
                warnings.append("unified module does not define simulation_step(buf, dt)")
        except SyntaxError as exc:
            warnings.append(f"unified module is not parseable Python: {exc}")
        if has_real_params:
            missing = [name for name, value in list(constants.items())[:24]
                       if isinstance(value, (int, float))
                       and abs(float(value)) > 1e-9
                       and not _literal_present(code, float(value))]
            if len(missing) > max(2, len(constants) // 2):
                warnings.append(
                    "most extracted SI constants are not bound as literals in "
                    f"the unified module (e.g. {', '.join(missing[:4])})")
    return warnings


def _literal_present(code: str, value: float) -> bool:
    """True when ``value`` (or a rounded repr) appears as a numeric literal."""
    candidates = {repr(value), f"{value:.6g}", f"{value:.10g}"}
    for cand in candidates:
        if not cand or cand in ("0", "0.0"):
            continue
        if cand.rstrip("0").rstrip(".") in code or cand in code:
            return True
    return False


_UNIT_SCALE_FACTORS = (1e-9, 1e-6, 1e-3, 1e3, 1e6, 1e9, 180.0 / math.pi, 9.80665)


def _detect_unit_scaling(observed: float, bound: float) -> Optional[Dict[str, Any]]:
    """Detect a common SI unit-conversion factor between observed and bound.

    Returns {"factor": f, "direction": "divide"|"multiply", "observed": o,
    "bound": b} when dividing/multiplying the observed value by a common
    factor makes it consistent with the invariant bound.
    """
    if not (math.isfinite(observed) and math.isfinite(bound)) or bound == 0.0:
        return None
    if observed == 0.0:
        return None
    # The unscaled observed value must actually violate the bound, otherwise
    # there is no unit-scaling story to tell.
    if abs(observed) <= abs(bound):
        return None
    best: Optional[Dict[str, Any]] = None
    best_score = float("inf")
    for factor in _UNIT_SCALE_FACTORS:
        for direction, scaled in (("divide", observed / factor),
                                  ("multiply", observed * factor)):
            if scaled == 0.0 or not math.isfinite(scaled):
                continue
            if abs(scaled) > abs(bound):
                continue
            # Prefer the conversion that lands closest to the bound on a
            # log scale: 2.84e6 / 1e6 = 2.84 (near bound 10) beats
            # 2.84e6 * 1e-9 = 0.00284 (absurdly far below it).
            score = abs(math.log10(abs(scaled / bound)))
            # Tie-break toward "divide": observed * 1e-6 == observed / 1e6,
            # but the divide form names the canonical SI prefix factor.
            better = score < best_score or (
                score == best_score and direction == "divide"
                and (best is None or best["direction"] != "divide"))
            if better:
                best_score = score
                best = {"factor": factor, "direction": direction,
                        "observed": observed, "bound": bound, "scaled": scaled}
    return best


def _failure_topic_keywords(blueprint: Any, raw_topic: str, max_words: int = 3) -> List[str]:
    """Top 2-3 COMPLETE domain keywords for failure re-search queries.

    Sources the blueprint's own literature queries first (they are already
    technical keyword strings), falls back to the hypothesis/title words.
    Words are taken whole — never sliced mid-word.
    """
    candidates: List[str] = []
    for q in (getattr(blueprint, "search_queries", None) or []):
        candidates.extend(re.findall(r"[A-Za-z][A-Za-z0-9_-]*", str(q)))
    if not candidates:
        candidates = re.findall(r"[A-Za-z][A-Za-z0-9_-]*", raw_topic or "")
    stop = {"the", "a", "an", "of", "and", "or", "for", "with", "using",
            "model", "system", "study", "analysis", "simulation", "via",
            "this", "that", "into", "from", "equation", "equations"}
    seen: List[str] = []
    for w in candidates:
        low = w.lower().strip("-_")
        if len(low) < 3 or low in stop:
            continue
        if low not in {s.lower() for s in seen}:
            seen.append(w)
        if len(seen) >= max_words:
            break
    return seen or ([raw_topic] if raw_topic else [])


def formulate_diagnostic_search_query(blueprint: ResearchBlueprint,
                                      failure_result: Any) -> List[str]:
    """Closed-loop telemetry-guided re-search queries for DIVERGED/FALSIFIED.

    Returns a list of targeted literature queries (strings). Unit-scaling
    diagnostics are exposed via :func:`unit_scaling_diagnostic` on the same
    failure payload.
    """
    raw_topic = re.sub(r"\s+", " ",
                       blueprint.falsifiable_hypothesis or blueprint.title or "").strip()
    # Complete domain keywords only (no mid-word slicing): top technical terms
    # from the blueprint's own search queries, max 4 words total per query.
    topic_words = _failure_topic_keywords(blueprint, raw_topic)
    topic = " ".join(topic_words)
    status = ""
    telemetry: Dict[str, Any] = {}
    counterexample = ""
    if isinstance(failure_result, dict):
        status = str(failure_result.get("status") or "")
        telemetry = failure_result.get("telemetry") or {}
        counterexample = str(failure_result.get("counterexample") or
                             failure_result.get("failure") or "")
    else:
        status = str(getattr(failure_result, "status", "") or "")
        telemetry = getattr(failure_result, "telemetry", None) or {}
        counterexample = str(getattr(failure_result, "failure_counterexample", "") or "")
    status = status.upper()
    queries: List[str] = []
    # Max 4 words total: top domain keywords + 1 concise failure-mode term.
    if status == "DIVERGED" or "non-finite" in counterexample.lower() \
            or "diverged" in counterexample.lower():
        queries.append(f"{topic} stability" if topic else "numerical stability")
        queries.append(f"{topic} convergence" if topic else "fixed point convergence")
    if status == "FALSIFIED":
        # Unit-scaling diagnostic: observed metric vs invariant bound.
        diag = unit_scaling_diagnostic(blueprint, telemetry, counterexample)
        if diag:
            unit = "MW/m^2" if diag.get("si_unit") == "W/m^2" else (diag.get("si_unit") or "unit")
            queries.append(f"{topic} {unit} conversion" if topic else f"{unit} conversion")
        queries.append(f"{topic} counterexample" if topic else "regime breakdown")
    if not queries:
        queries.append(f"{topic} verification" if topic else "governing equations")
    seen, out = set(), []
    for q in queries:
        if q and q not in seen:
            seen.add(q)
            out.append(q)
    return out[:4]


def unit_scaling_diagnostic(blueprint: ResearchBlueprint,
                            telemetry: Dict[str, Any],
                            counterexample: str = "") -> Optional[Dict[str, Any]]:
    """Detect whether a FALSIFIED invariant is a pure SI unit-scaling issue.

    Compares the observed metric (from telemetry or the counterexample text)
    against the invariant bound and checks for common conversion factors
    (10^3, 10^6, 180/pi, 9.80665). Returns a diagnostic dict or None.
    """
    # Find the first violated invariant bound from the counterexample text.
    # Counterexample format: `assertion` (variable_name) observed {...}
    bound: Optional[float] = None
    variable: str = ""
    m = re.search(r"`([^`]+)`\s*\(([^)]+)\)\s*observed", counterexample or "")
    if m:
        assertion, variable = m.group(1), m.group(2)
        bm = re.search(r"(<=|>=|<|>)\s*(-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)", assertion)
        if bm:
            try:
                bound = float(bm.group(2))
            except ValueError:
                bound = None
    observed: Optional[float] = None
    # Prefer telemetry obs_<variable> or obs_* entries.
    for key, val in (telemetry or {}).items():
        if not isinstance(val, (int, float)) or isinstance(val, bool):
            continue
        k = key.lower()
        if variable and (variable.lower() in k or k.endswith(variable.lower())):
            observed = float(val)
            break
    if observed is None:
        # Fall back to the first numeric value inside the observed {...} dict.
        om = re.search(r"observed\s*\{([^}]*)\}", counterexample or "")
        if om:
            nums = re.findall(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?", om.group(1))
            if nums:
                try:
                    observed = float(nums[0])
                except ValueError:
                    observed = None
    if observed is None or bound is None:
        return None
    diag = _detect_unit_scaling(observed, bound)
    if diag is None:
        return None
    # Infer the likely SI unit from the variable name for the diagnostic hint.
    name = (variable or "").lower()
    si_unit = ""
    if "heat_flux" in name or "flux" in name:
        si_unit = "W/m^2"
    elif "heat_load" in name or "load" in name:
        si_unit = "J/m^2"
    elif "decel" in name or "accel" in name or name.endswith("_g"):
        si_unit = "m/s^2"
    elif "altitude" in name or name.endswith("_km") or "height" in name:
        si_unit = "m"
    elif "velocity" in name or name.endswith("_ms") or "_v_" in name:
        si_unit = "m/s"
    diag["si_unit"] = si_unit
    diag["variable"] = variable
    return diag
