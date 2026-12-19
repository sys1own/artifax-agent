"""Certified design-space coverage (v1.5, P1-A; Layer 3, zero LLM, deterministic).

The optimizer treats every certified validity box as a hard domain constraint, so a Pareto front is only ever a statement
about the part of the declared design box where EVERY active component is inside its certified box. v1.4 never measured that
part: a run whose components were certified on a 0.5 % sliver of the declared velocity range reported
`PARETO_CONVERGED_CERTIFIED` with "Open Bottlenecks: None".

`compute_coverage` probes the compiled simulator on a fixed Latin-hypercube (every axis stratified into `n` cells) plus the
box corners and centre, and reports

  * the certified box fraction (share of probes where every component is inside its certified box),
  * per design variable the certified hull `[cert_lo, cert_hi]` against the declared `[task_lo, task_hi]`, and the uncovered
    sub-intervals of that axis,
  * the feasibility-weighted coverage: among probes that satisfy every hard constraint (evaluated by the components, also
    outside their certified boxes), the share that lies inside the certified region. A hard constraint that is violated
    outside the certified region is evidence that the uncovered sub-box holds no feasible design; a constraint-feasible
    uncovered sub-box is a genuine gap,
  * for every (component, port) breached by an uncovered feasible probe, the exact validity interval that would cover it.

It is measured, not proved: the sample resolution is `1/n` of every axis and is disclosed with the report.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..schemas.system_ir import SystemModelIR
from .cargo_driver import run_simulator
from .differential import SplitMix64

__all__ = ["CoverageReport", "AxisCoverage", "compute_coverage", "latin_hypercube", "coverage_contraction",
           "COVERAGE_SAMPLES", "COVERAGE_TOL", "CONTRACTION_TOL", "AXIS_BINS"]

COVERAGE_SAMPLES = 1024
COVERAGE_TOL = 0.02          # at most 2 % of the constraint-feasible probes may lie outside the certified region
CONTRACTION_TOL = 0.02       # a candidate may lose at most 2 % of the parent's certified probes / axis span
AXIS_BINS = 32
_STATUS_EVALUABLE = ("CertifiedInDomain", "UnverifiedExtrapolation")


def latin_hypercube(ir: SystemModelIR, n: int = COVERAGE_SAMPLES, seed: int = 0xC0FE5EED) -> list[list[float]]:
    """Deterministic stratified sample of the declared design box: each axis has exactly one point per 1/n cell; the box
    corners (up to 6 axes) and the centre are prepended so boundary behaviour is always observed."""
    dvs = list(ir.design_variables)
    d = len(dvs)
    rng = SplitMix64(seed)
    cols: list[list[float]] = []
    for dv in dvs:
        perm = list(range(n))
        for i in range(n - 1, 0, -1):
            j = int(rng.next_f64() * (i + 1)) % (i + 1)
            perm[i], perm[j] = perm[j], perm[i]
        cols.append([dv.lo + ((perm[i] + rng.next_f64()) / n) * (dv.hi - dv.lo) for i in range(n)])
    pts = [[cols[j][i] for j in range(d)] for i in range(n)]
    special: list[list[float]] = [[0.5 * (dv.lo + dv.hi) for dv in dvs]]
    if 0 < d <= 6:
        for mask in range(1 << d):
            special.append([dvs[j].hi if (mask >> j) & 1 else dvs[j].lo for j in range(d)])
    return special + pts


@dataclass(frozen=True)
class AxisCoverage:
    name: str
    task_lo: float
    task_hi: float
    cert_lo: float | None
    cert_hi: float | None
    ratio: float
    uncovered: tuple[tuple[float, float], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "task_lo": self.task_lo, "task_hi": self.task_hi, "cert_lo": self.cert_lo,
                "cert_hi": self.cert_hi, "ratio": self.ratio, "uncovered": [list(u) for u in self.uncovered]}


@dataclass
class CoverageReport:
    model_blake3: str
    samples: int
    certified: int
    evaluable: int
    feasible: int
    feasible_certified: int
    axes: tuple[AxisCoverage, ...]
    breaches: tuple[dict[str, Any], ...] = ()
    dominating_gain: float = 0.0
    error: str | None = None
    mask: tuple[bool, ...] = field(default=(), repr=False)

    @property
    def box_fraction(self) -> float:
        return self.certified / self.samples if self.samples else 0.0

    @property
    def min_axis_ratio(self) -> float:
        return min((a.ratio for a in self.axes), default=1.0)

    @property
    def feasible_fraction(self) -> float:
        """Share of the constraint-feasible probes that lie inside the certified region (1.0 when none are feasible)."""
        return 1.0 if self.feasible == 0 else self.feasible_certified / self.feasible

    @property
    def uncovered_feasible(self) -> int:
        return self.feasible - self.feasible_certified

    @property
    def ok(self) -> bool:
        """The gate: nothing constraint-feasible is left outside the certified region (within COVERAGE_TOL)."""
        return self.error is None and (self.feasible == 0 or 1.0 - self.feasible_fraction <= COVERAGE_TOL + 1e-12)

    def to_dict(self) -> dict[str, Any]:
        return {"model_blake3": self.model_blake3, "samples": self.samples, "certified": self.certified,
                "evaluable": self.evaluable, "feasible": self.feasible, "feasible_certified": self.feasible_certified,
                "box_fraction": self.box_fraction, "min_axis_ratio": self.min_axis_ratio,
                "feasible_fraction": self.feasible_fraction, "ok": self.ok, "tolerance": COVERAGE_TOL,
                "axes": [a.to_dict() for a in self.axes], "breaches": list(self.breaches),
                "dominating_gain": self.dominating_gain, "error": self.error}


def _finite(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _uncovered_intervals(lo: float, hi: float, covered_bins: Sequence[bool]) -> tuple[tuple[float, float], ...]:
    n = len(covered_bins)
    w = (hi - lo) / n
    out: list[tuple[float, float]] = []
    start: int | None = None
    for i, c in enumerate(list(covered_bins) + [True]):
        if not c and start is None:
            start = i
        elif c and start is not None:
            out.append((lo + start * w, lo + i * w))
            start = None
    return tuple(out)


def _feasible(res: Mapping[str, Any]) -> bool:
    if res.get("status") not in _STATUS_EVALUABLE:
        return False
    slacks = [_finite(v) for v in (res.get("slacks") or {}).values()]
    return all(s is not None and s >= 0.0 for s in slacks)


def _objective_gain(task_objs: Sequence[Any], res: Mapping[str, Any], front: Sequence[Mapping[str, Any]]) -> float:
    """Largest relative improvement of an uncovered probe over the best certified front value of any objective."""
    best = 0.0
    for o in task_objs:
        a = _finite((res.get("objectives") or {}).get(o.objective_id))
        vals = [v for v in (_finite((p.get("objectives") or {}).get(o.objective_id)) for p in front) if v is not None]
        if a is None or not vals:
            continue
        ref = max(vals) if o.direction == "MAXIMIZE" else min(vals)
        gain = (a - ref) if o.direction == "MAXIMIZE" else (ref - a)
        best = max(best, gain / max(abs(ref), 1e-12))
    return best


def compute_coverage(ir: SystemModelIR, binary: Path, *, task: Any = None, front: Sequence[Mapping[str, Any]] = (),
                     n: int = COVERAGE_SAMPLES, points: Sequence[Sequence[float]] | None = None) -> CoverageReport:
    """Probe the compiled simulator over the declared box and summarise the certified region (never raises)."""
    pts = [list(p) for p in (points if points is not None else latin_hypercube(ir, n))]
    dvs = list(ir.design_variables)
    try:
        results = run_simulator(binary, {"cmd": "probe", "points": pts})["results"]
    except Exception as exc:  # noqa: BLE001 - coverage unknown is reported, and the termination gate fails closed on it
        return CoverageReport(ir.model_blake3, len(pts), 0, 0, 0, 0, (), error=f"{type(exc).__name__}: {str(exc)[:200]}")
    certified = [r.get("status") == "CertifiedInDomain" for r in results]
    evaluable = sum(1 for r in results if r.get("status") in _STATUS_EVALUABLE)
    feasible_idx = [i for i, r in enumerate(results) if _feasible(r)]
    feas_cert = sum(1 for i in feasible_idx if certified[i])
    axes: list[AxisCoverage] = []
    for j, dv in enumerate(dvs):
        xs = [pts[i][j] for i, c in enumerate(certified) if c]
        span = dv.hi - dv.lo
        bins = [False] * AXIS_BINS
        for x in xs:
            bins[min(AXIS_BINS - 1, max(0, int((x - dv.lo) / span * AXIS_BINS)))] = True
        if xs:
            lo, hi = min(xs), max(xs)
            axes.append(AxisCoverage(dv.name, dv.lo, dv.hi, lo, hi, (hi - lo) / span if span > 0 else 1.0,
                                     _uncovered_intervals(dv.lo, dv.hi, bins)))
        else:
            axes.append(AxisCoverage(dv.name, dv.lo, dv.hi, None, None, 0.0, ((dv.lo, dv.hi),)))
    # exact validity intervals that would cover the uncovered, constraint-feasible probes (per component port)
    agg: dict[tuple[str, str], dict[str, Any]] = {}
    gain = 0.0
    objs = list(getattr(task, "objectives", ()) or ())
    for i in feasible_idx:
        if certified[i]:
            continue
        r = results[i]
        if objs and front:
            gain = max(gain, _objective_gain(objs, r, front))
        for v in r.get("violations") or ():
            key = (str(v.get("component_id")), str(v.get("port_name")))
            obs, clo, chi = _finite(v.get("observed")), _finite(v.get("certified_lo")), _finite(v.get("certified_hi"))
            if obs is None or clo is None or chi is None:
                continue
            a = agg.setdefault(key, {"component_id": key[0], "port_name": key[1], "certified_lo": clo,
                                     "certified_hi": chi, "needed_lo": min(clo, obs), "needed_hi": max(chi, obs),
                                     "count": 0, "design_lo": {}, "design_hi": {}})
            a["needed_lo"], a["needed_hi"] = min(a["needed_lo"], obs), max(a["needed_hi"], obs)
            a["count"] += 1
            for j, dv in enumerate(dvs):
                a["design_lo"][dv.name] = min(a["design_lo"].get(dv.name, math.inf), pts[i][j])
                a["design_hi"][dv.name] = max(a["design_hi"].get(dv.name, -math.inf), pts[i][j])
    breaches = tuple(sorted(agg.values(), key=lambda a: (-a["count"], a["component_id"], a["port_name"]))[:6])
    return CoverageReport(ir.model_blake3, len(pts), sum(certified), evaluable, len(feasible_idx), feas_cert, tuple(axes),
                          breaches, gain, None, tuple(certified))


def coverage_contraction(parent: CoverageReport, child: CoverageReport) -> dict[str, Any] | None:
    """None when `child` keeps the parent's certified region; otherwise the exact contraction (same probe points).

    Strict contraction = the child loses more than CONTRACTION_TOL of the probes the parent certified, or shrinks the certified
    hull of any design variable by more than CONTRACTION_TOL of its declared span."""
    if parent.error or child.error or parent.certified == 0 or len(parent.mask) != len(child.mask):
        return None
    lost = sum(1 for p, c in zip(parent.mask, child.mask) if p and not c)
    lost_frac = lost / parent.certified
    shrunk = []
    for pa, ca in zip(parent.axes, child.axes):
        if pa.cert_lo is None:
            continue
        span = pa.task_hi - pa.task_lo
        c_lo, c_hi = (ca.cert_lo, ca.cert_hi) if ca.cert_lo is not None else (pa.cert_hi, pa.cert_lo)
        loss = max(0.0, (c_lo - pa.cert_lo)) + max(0.0, (pa.cert_hi - c_hi))
        if span > 0 and loss / span > CONTRACTION_TOL:
            shrunk.append({"axis": pa.name, "parent": [pa.cert_lo, pa.cert_hi],
                           "candidate": [ca.cert_lo, ca.cert_hi], "task": [pa.task_lo, pa.task_hi]})
    if lost_frac <= CONTRACTION_TOL and not shrunk:
        return None
    return {"lost_fraction": lost_frac, "parent_box_fraction": parent.box_fraction,
            "candidate_box_fraction": child.box_fraction, "shrunk_axes": shrunk}
