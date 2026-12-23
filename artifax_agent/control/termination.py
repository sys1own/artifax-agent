"""Formal absorbing terminal predicates (Layer 4, zero LLM).

Evaluated at the end of every cycle, in this order (BUDGET_EXHAUSTED_CHECKPOINTED is raised by the BudgetGovernor
itself the moment any pre-flight reservation or cycle/wall-clock check is denied):

  DEFINITIVE_INFEASIBILITY_CERTIFIED  a sealed tag-0x17 certificate (Z3 MUS or interval branch-and-bound) exists
  CONDITIONAL_INFEASIBILITY_CERTIFIED  the same, but it rests on premises the user did not state (they are listed)
  GOAL_ACHIEVED_CERTIFIED             full closure, every objective has a locked target met by a certified feasible
                                      design, and no unresolved L3 contradiction remains
  PARETO_CONVERGED_CERTIFIED          full closure, non-empty certified front, no dominating extrapolation alert, and
                                      (a) a Falsum-certified bound closes the relative optimality gap <= tol, or
                                      (b) over W complete-closure cycles the relative hypervolume gain stays below eps
                                      with no unexamined Tier-4 upgrade left; both require every locked objective to
                                      carry a value on the certified front (full objective coverage) and (v1.5) that the
                                      certified region covers the constraint-feasible part of the declared design box:
                                      a front certified over a sliver of the box is not a converged Pareto set
  STALLED_CIRCUIT_BREAKER             5 consecutive zero-progress cycles, or 3 duplicate fingerprints in 6 cycles
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from ..schemas.task_spec import TaskSpec

__all__ = ["TerminationState", "evaluate_termination", "optimality_gap", "STALL_CYCLES", "DUPLICATE_LIMIT",
           "DUPLICATE_WINDOW", "stall_breakdown_text"]

STALL_CYCLES = 5
DUPLICATE_LIMIT = 3
DUPLICATE_WINDOW = 6


@dataclass
class TerminationState:
    task: TaskSpec
    closure_complete: bool
    front: Sequence[Mapping[str, Any]] = ()
    dominating_alerts: int = 0
    unresolved_contradictions: int = 0
    tier4_pending: bool = False
    certified_bounds: Mapping[str, float] = field(default_factory=dict)  # objective_id -> certified bound
    hv_history: Sequence[float] = ()  # hypervolume of each complete-closure cycle, oldest first
    infeasibility_certificate: str | None = None  # certificate digest
    infeasibility_assumed: tuple[str, ...] = ()  # premises of that certificate the user did not state
    no_progress_streak: int = 0
    duplicate_cycles: Sequence[int] = ()  # cycle ids that produced a duplicate fingerprint
    current_cycle: int = 0
    coverage_ok: bool = True  # v1.5: nothing constraint-feasible lies outside the certified region (sim.coverage)
    coverage_note: str = ""
    open_bottlenecks: int = 0
    hv_ref_valid: bool | None = None
    anchors_polished: bool | None = None
    endpoint_verified: bool | None = None
    stall_causes: Mapping[str, int] = field(default_factory=dict)  # zero-progress cycles of the current streak by cause
    recovery_pending: bool = False
    idle_cycles: int = 0             # consecutive closed, feasible cycles with nothing left to propose
    #: problem-space map (optional, defaults keep every existing caller unchanged)
    limits_certified: int = 0        # bottlenecks promoted to PHYSICAL_LIMIT_CERTIFIED
    frontier_open: int = -1          # size of the LIVE filtered `rank_bottlenecks(..., problem_space=ps)` list; -1 = unknown
    frontier_all_terminal: bool = False   # every mapped bottleneck is RESOLVED or PHYSICAL_LIMIT_CERTIFIED
    frontier_note: str = ""


def _best(front: Sequence[Mapping[str, Any]], objective_id: str, direction: str) -> float | None:
    vals = []
    for p in front:
        try:
            v = float((p.get("objectives") or {}).get(objective_id))
        except (TypeError, ValueError):
            continue
        if math.isfinite(v):
            vals.append(v)
    if not vals:
        return None
    return max(vals) if direction == "MAXIMIZE" else min(vals)


def optimality_gap(best: float, bound: float, direction: str) -> float:
    """Relative gap between the best certified design and a certified physical bound (>= 0 when consistent).

    Symmetric in the objective's polarity: MAXIMIZE closes against a certified upper bound U_cert
    ((U_cert - f_max) / max(|U_cert|, 1e-9)); MINIMIZE closes against a certified lower bound L_cert
    ((f_min - L_cert) / max(|L_cert|, 1e-9))."""
    gap = (bound - best) if direction == "MAXIMIZE" else (best - bound)
    return gap / max(abs(bound), 1e-9)


_STALL_LABELS = {
    "PROJECTION_FAILURE": "formulation/projection failure (nothing was verified)",
    "TOKEN_CAP": "per-cycle token cap",
    "INCONCLUSIVE_VERIFICATION": "inconclusive verification",
    "REPEATED_IDEA": "repeated or refuted idea",
    "NO_PROGRESS": "no improvement",
}


def stall_breakdown_text(causes: Mapping[str, int]) -> str:
    """`"(4 formulation/projection failure (nothing was verified), 1 inconclusive verification)"`, plus a plain statement
    when the whole streak is a formulation loop: the circuit breaker fires either way (hard cap unchanged), but the verdict
    reason then says the run did not hit a physics dead end."""
    items = [(k, int(v)) for k, v in sorted(causes.items(), key=lambda kv: (-kv[1], kv[0])) if int(v) > 0]
    if not items:
        return ""
    text = " (" + ", ".join(f"{n} {_STALL_LABELS.get(k, k.lower())}" for k, n in items) + ")"
    if len(items) == 1 and items[0][0] == "PROJECTION_FAILURE":
        text += ": a formulation loop, not a physics dead end; the verifier-facing form of the open law never compiled"
    return text


def _multiobjective_pareto_sound(s: TerminationState) -> bool:
    """Soundness gate for numerical multi-objective Pareto certification.

    A plateau is evidence only when it is measured against a valid nonzero strictly dominating reference, after the
    deterministic anchor/continuation polish and endpoint verification completed on the committed model. Missing metadata
    is fail-closed: legacy or malformed optimizer output cannot silently certify a front."""
    if len(s.task.objectives) < 2:
        return True
    hv = [float(h) for h in s.hv_history if h is not None and math.isfinite(float(h))]
    return (
        s.open_bottlenecks == 0
        and bool(hv)
        and hv[-1] > 0.0
        and s.hv_ref_valid is True
        and s.anchors_polished is True
        and s.endpoint_verified is True
    )


def evaluate_termination(s: TerminationState) -> tuple[str | None, str]:
    pol = s.task.stopping_policy
    if s.infeasibility_certificate and s.infeasibility_assumed:
        listed = "; ".join(s.infeasibility_assumed[:6])
        more = len(s.infeasibility_assumed) - 6
        return "CONDITIONAL_INFEASIBILITY_CERTIFIED", (
            f"sealed infeasibility certificate {s.infeasibility_certificate[:16]} holds only if these AI-assumed premises do: "
            f"{listed}" + (f"; and {more} more" if more > 0 else ""))
    if s.infeasibility_certificate:
        return "DEFINITIVE_INFEASIBILITY_CERTIFIED", f"sealed infeasibility certificate {s.infeasibility_certificate[:16]}"
    if s.closure_complete and s.front and s.unresolved_contradictions == 0:
        objs = s.task.objectives
        if all(o.target_value is not None for o in objs):
            met = []
            for o in objs:
                b = _best(s.front, o.objective_id, o.direction)
                met.append(b is not None and (b >= o.target_value if o.direction == "MAXIMIZE" else b <= o.target_value))
            if all(met):
                return "GOAL_ACHIEVED_CERTIFIED", "every locked objective target met by a certified feasible design"
        # P1-5: convergence needs every locked objective bound to a certified output with a value on the front; a model
        # whose front carries `Objectives: {}` (or a subset) is incomplete, never "converged"
        covered = all(_best(s.front, o.objective_id, o.direction) is not None for o in objs)
        # FRONTIER_EXHAUSTED_CERTIFIED: nothing is left to attack (live ranking empty), every mapped bottleneck is resolved or a
        # proven physical limit, and at least one limit is proven; a target the physics rules out is a result, not a stall
        if (s.limits_certified >= 1 and s.frontier_open == 0 and s.frontier_all_terminal and covered and s.coverage_ok):
            return "FRONTIER_EXHAUSTED_CERTIFIED", (s.frontier_note or f"{s.limits_certified} proven physical limit(s); "
                                                    "every other bottleneck resolved")
        if s.dominating_alerts == 0 and covered and s.coverage_ok and _multiobjective_pareto_sound(s):
            gaps = []
            for o in objs:
                b, u = _best(s.front, o.objective_id, o.direction), s.certified_bounds.get(o.objective_id)
                gaps.append(None if b is None or u is None else optimality_gap(b, u, o.direction))
            if gaps and all(g is not None and -1e-12 <= g <= pol.optimality_gap_tol for g in gaps):
                return "PARETO_CONVERGED_CERTIFIED", ("certified bound closes the optimality gap: "
                                                      + ", ".join(f"{g:.4%}" for g in gaps))
            w = pol.hv_plateau_window
            hv = [h for h in s.hv_history if h is not None and math.isfinite(h)]
            if len(hv) >= w and not s.tier4_pending:
                window = hv[-w:]
                rel = (window[-1] - window[0]) / max(abs(window[0]), 1e-12)
                if rel < pol.hv_plateau_rel_eps:
                    return "PARETO_CONVERGED_CERTIFIED", f"hypervolume plateau over {w} cycles ({rel:+.4%})"
    idle_limit = max(STALL_CYCLES, pol.hv_plateau_window + 1)
    if s.idle_cycles >= idle_limit:    # a sound front converged above; this one can not change without a new proposal
        why = ("the optimiser could not verify the extreme points of the front" if s.endpoint_verified is False
               else "the certification conditions for the front are not met")
        return ("STALLED_CIRCUIT_BREAKER", f"{s.idle_cycles} cycles with nothing left to propose and no certificate: {why}; "
                "the front is reported as uncertified")
    if s.recovery_pending:
        return None, ""
    recent = [c for c in s.duplicate_cycles if c > s.current_cycle - DUPLICATE_WINDOW]
    if len(recent) >= DUPLICATE_LIMIT:
        return "STALLED_CIRCUIT_BREAKER", f"{len(recent)} duplicate fingerprints within {DUPLICATE_WINDOW} cycles"
    if s.no_progress_streak >= STALL_CYCLES:
        return ("STALLED_CIRCUIT_BREAKER",
                f"{s.no_progress_streak} consecutive cycles without progress" + stall_breakdown_text(s.stall_causes))
    return None, ""
