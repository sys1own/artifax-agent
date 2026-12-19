"""32-point SplitMix64 differential verification: native Rust simulator vs isolated Python reference oracle (Layer 2).

A port is held to 1e-11 when it and everything upstream of it is evaluated by sequential algebraic blocks only, and to
1e-8 when any Newton/Anderson closure, implicit residual or ODE integration feeds it. EvalStatus must agree on every
point (32/32). Differences are mixed absolute/relative: |a - b| <= tol * max(1, |a|, |b|).
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ..schemas.system_ir import SystemModelIR
from .cargo_driver import run_simulator
from .domain_sampler import port_scale
from .py_oracle import run_oracle

__all__ = ["SplitMix64", "sample_points", "port_tolerances", "compare", "differential_check", "DifferentialReport",
           "TOL_ALGEBRAIC", "TOL_COUPLED", "N_POINTS"]

TOL_ALGEBRAIC = 1e-11
TOL_COUPLED = 1e-8
N_POINTS = 32
_MASK = (1 << 64) - 1


class SplitMix64:
    """Bit-identical twin of artifax_sim_runtime::optimizer::SplitMix64."""

    def __init__(self, seed: int) -> None:
        self.state = seed & _MASK

    def next_u64(self) -> int:
        self.state = (self.state + 0x9E3779B97F4A7C15) & _MASK
        z = self.state
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & _MASK
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & _MASK
        return z ^ (z >> 31)

    def next_f64(self) -> float:
        return (self.next_u64() >> 11) * (1.0 / 9007199254740992.0)


def sample_points(ir: SystemModelIR, n: int = N_POINTS, seed: int | None = None) -> list[list[float]]:
    rng = SplitMix64(int(ir.model_blake3[:16], 16) if seed is None else seed)
    return [[d.lo + rng.next_f64() * (d.hi - d.lo) for d in ir.design_variables] for _ in range(n)]


def port_tolerances(ir: SystemModelIR) -> dict[str, float]:
    """component_id -> tolerance, propagating 'coupled' downstream along wires."""
    coupled = {cid for b in ir.execution_plan if b.solver_strategy != "SEQUENTIAL_EVAL" for cid in b.component_ids}
    coupled |= {c.component_id for c in ir.components if c.program_kind.value != "ALGEBRAIC_MAP"}
    changed = True
    while changed:
        changed = False
        for w in ir.wires:
            if w.src_component in coupled and not w.dst_component.startswith("$") and w.dst_component not in coupled:
                coupled.add(w.dst_component)
                changed = True
    return {c.component_id: (TOL_COUPLED if c.component_id in coupled else TOL_ALGEBRAIC) for c in ir.components}


@dataclass
class DifferentialReport:
    points: int
    status_parity: int
    max_err_algebraic: float = 0.0
    max_err_coupled: float = 0.0
    mismatches: list[dict[str, Any]] = field(default_factory=list)

    @property
    def max_rel_err(self) -> float:
        return max(self.max_err_algebraic, self.max_err_coupled)

    @property
    def passed(self) -> bool:
        return self.status_parity == self.points and not self.mismatches

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "passed": self.passed, "max_rel_err": self.max_rel_err}


def _err(a: Any, b: Any, scale: float = 1.0) -> float:
    """Mixed absolute/relative difference. `scale` is the port's own characteristic magnitude: the absolute floor is
    min(1, scale), so a port that is O(1) or larger is compared exactly as before while a micro-scale port (1e-24) is no
    longer trivially "equal" to anything below 1e-11."""
    if a is None or b is None:
        return 0.0 if a is None and b is None else math.inf
    a, b = float(a), float(b)
    return abs(a - b) / max(min(1.0, scale), abs(a), abs(b))


def compare(ir: SystemModelIR, native: list[dict], oracle: list[dict]) -> DifferentialReport:
    tol = port_tolerances(ir)
    obj_src = {w.dst_port: w.src_component for w in ir.wires if w.dst_component.startswith("$")}
    rep = DifferentialReport(points=len(native), status_parity=0)
    scales: dict[str, list[float]] = {}
    for r in (*native, *oracle):  # per-key magnitude over every point of both sides (scale-invariant floor)
        for tbl in ("ports", "objectives", "constraints", "slacks", "thresholds"):
            for k, v in (r.get(tbl) or {}).items():
                if v is not None:
                    scales.setdefault(f"{tbl}.{k}", []).append(float(v))
    for i, (rn, ro) in enumerate(zip(native, oracle)):
        if rn["status"] == ro["status"]:
            rep.status_parity += 1
        else:
            rep.mismatches.append({"point": i, "kind": "STATUS", "native": rn["status"], "oracle": ro["status"]})
        keyed = [(f"ports.{k}", rn["ports"].get(k), ro["ports"].get(k), tol.get(k.split(".", 1)[0], TOL_COUPLED))
                 for k in sorted(set(rn["ports"]) | set(ro["ports"]))]
        for group in ("objectives", "constraints", "slacks", "thresholds"):
            keyed += [(f"{group}.{k}", rn[group].get(k), ro[group].get(k), tol.get(obj_src.get(k, ""), TOL_COUPLED))
                      for k in sorted(set(rn[group]) | set(ro[group]))]
        for key, a, b, t in keyed:
            e = _err(a, b, port_scale(scales.get(key, ())))
            if t == TOL_ALGEBRAIC:
                rep.max_err_algebraic = max(rep.max_err_algebraic, e)
            else:
                rep.max_err_coupled = max(rep.max_err_coupled, e)
            if e > t:
                rep.mismatches.append({"point": i, "kind": "VALUE", "key": key, "native": a, "oracle": b, "err": e,
                                       "tol": t})
    return rep


def differential_check(ir: SystemModelIR, native_binary: Path, oracle_runner: Path, *, n: int = N_POINTS,
                       seed: int | None = None) -> DifferentialReport:
    pts = sample_points(ir, n, seed)
    native = run_simulator(native_binary, {"cmd": "probe", "points": pts})["results"]
    oracle = run_oracle(oracle_runner, {"cmd": "probe", "points": pts})["results"]
    if len(native) != n or len(oracle) != n:
        rep = DifferentialReport(points=n, status_parity=0)
        rep.mismatches.append({"kind": "COUNT", "native": len(native), "oracle": len(oracle)})
        return rep
    return compare(ir, native, oracle)
