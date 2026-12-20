"""Level 4: regression and Strong-Replaceability supersession (Layer 3, zero LLM).

Guards (Yu & Sangiovanni-Vincentelli, Strong Replaceability for Feedback Composition):
  1 fidelity monotonicity       L4_FIDELITY_DOWNGRADE_FORBIDDEN (unless a refutation MUS forces the downgrade)
  2 interface port subsumption  L4_PORT_SUBSUMPTION_BROKEN:<dst>.<port>
  3 swap + BLT recompute        swap_component (preserving superseded_lineage)
  4 Levels 1-3 + differential   L4_SUPERSESSION_SUBGATE_FAILED:<code>   (run by the pipeline)
  5 SCC receptiveness           L4_FEEDBACK_REPLACEABILITY_DEADLOCK     (32 probes, every coupled solve converges)
  6 regression                  exact objective / slack bias shifts and delta hypervolume recorded, never a veto
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from ..composition.system_ir import build_system_ir, extend_wiring
from ..schemas.system_ir import CertifiedComponent, PortWire, SlotRole, SystemModelIR
from ..schemas.task_spec import TaskSpec
from ..sim.cargo_driver import run_simulator
from ..sim.differential import sample_points
from .gate_l1_static import LevelResult

__all__ = ["check_guards_1_2", "swap_component", "receptiveness_audit", "regression", "Receptiveness", "Regression",
           "RECEPTIVE_STATUSES", "N_RECEPTIVENESS_PROBES"]

N_RECEPTIVENESS_PROBES = 32
RECEPTIVE_STATUSES = frozenset({"CertifiedInDomain", "UnverifiedExtrapolation"})


def check_guards_1_2(parent: SystemModelIR, new_comp: CertifiedComponent, old_id: str, *,
                     forced_by_refutation: bool = False) -> LevelResult:
    old = parent.get_component(old_id)
    if old is None:
        return LevelResult(False, "L4_SUPERSEDED_COMPONENT_MISSING", f"{old_id} is not in the active model")
    if int(new_comp.fidelity_tier) < int(old.fidelity_tier) and not forced_by_refutation:
        return LevelResult(False, "L4_FIDELITY_DOWNGRADE_FORBIDDEN",
                           f"tier {int(new_comp.fidelity_tier)} < active tier {int(old.fidelity_tier)}")
    for w in parent.wires:
        if w.src_component != old_id:
            continue
        old_p, new_p = old.port(w.src_port), new_comp.port(w.src_port)
        if new_p is None or new_p.role != SlotRole.OUTPUT_PORT or tuple(new_p.si_dim_q7) != tuple(old_p.si_dim_q7):
            return LevelResult(False, f"L4_PORT_SUBSUMPTION_BROKEN:{w.dst_component}.{w.dst_port}",
                               f"{new_comp.component_id} does not provide {w.src_port} with the consumed dimension")
    return LevelResult(True, None, "fidelity monotone and interface subsumed")


def swap_component(parent: SystemModelIR, task: TaskSpec, new_comp: CertifiedComponent, old_id: str, *, cycle_id: int,
                   extra_wires: Sequence[PortWire] = ()) -> SystemModelIR:
    """Guard 3: replace old_id by new_comp, re-pointing its wires, and re-run Tarjan/Kahn/tearing."""
    new_id = new_comp.component_id
    wires: list[PortWire] = []
    for w in parent.wires:
        upd: dict[str, Any] = {}
        if w.src_component == old_id:
            upd["src_component"] = new_id
        if w.dst_component == old_id:
            if new_comp.port(w.dst_port) is None or new_comp.port(w.dst_port).role != SlotRole.INPUT_PORT:
                continue  # the new model does not consume this input
            upd["dst_component"] = new_id
        if upd:
            w = w.model_copy(update=upd)
            w = w.model_copy(update={"wire_id": f"w_{w.src_component.strip('$').lower()}_{w.src_port}__"
                                                f"{w.dst_component.strip('$').lower()}_{w.dst_port}"})
        wires.append(w)
    have = {(w.dst_component, w.dst_port) for w in wires}
    wires += [w for w in extra_wires if (w.dst_component, w.dst_port) not in have]
    comps = [c for c in parent.components if c.component_id != old_id] + [new_comp]
    # Repointing preserves the consumed interface, but it does not create wires for newly supplied metric outputs (nor for
    # inputs whose source was not already wired through the replaced component). Re-run the same deterministic unique-source
    # wiring used for additive integration; ambiguous or absent inputs are simply left open, exactly as there.
    wires = list(extend_wiring(task, [c for c in comps if c.component_id != new_id], wires, new_comp)[0])
    return build_system_ir(task, comps, wires, snapshot_seq=parent.snapshot_seq + 1, parent_digest=parent.model_blake3,
                           superseded_lineage=tuple(parent.superseded_lineage) + ((old_id, new_id, cycle_id),))


@dataclass
class Receptiveness:
    applicable: bool
    converged: int = 0
    probes: int = 0
    failures: list[dict[str, Any]] = field(default_factory=list)

    @property
    def fraction(self) -> float:
        return 1.0 if not self.applicable or self.probes == 0 else self.converged / self.probes


def receptiveness_audit(ir: SystemModelIR, candidate_id: str, binary: Path,
                        n: int = N_RECEPTIVENESS_PROBES) -> Receptiveness:
    """Guard 5: every coupled solve of the SCC holding the candidate converges (Newton/Anderson residual <= 1e-12
    inside the runtime) on n SplitMix64 probes; divergence, non-finite values or a singular DAE closure is deadlock."""
    block = ir.find_scc_containing(candidate_id)
    if block is None or not block.is_cyclic_scc:
        return Receptiveness(False)
    pts = sample_points(ir, n, seed=int(ir.model_blake3[32:48], 16))
    res = run_simulator(binary, {"cmd": "probe", "points": pts})["results"]
    rec = Receptiveness(True, probes=len(res))
    for pt, r in zip(pts, res):
        if r["status"] in RECEPTIVE_STATUSES:
            rec.converged += 1
        elif len(rec.failures) < 8:
            rec.failures.append({"design": dict(zip((d.name for d in ir.design_variables), pt)), "status": r["status"]})
    return rec


@dataclass
class Regression:
    delta_hypervolume: float | None
    bias_shifts: dict[str, float]
    hv_parent: float | None = None
    hv_candidate: float | None = None


def _mean_shift(parent_res, cand_res, table: str) -> dict[str, float]:
    out: dict[str, float] = {}
    keys = set()
    for r in parent_res:
        keys |= set((r.get(table) or {}).keys())
    for k in sorted(keys):
        diffs = [float(c[table][k]) - float(p[table][k]) for p, c in zip(parent_res, cand_res)
                 if (p.get(table) or {}).get(k) is not None and (c.get(table) or {}).get(k) is not None]
        if diffs:
            out[k if table == "objectives" else f"slack:{k}"] = sum(diffs) / len(diffs)
    return out


def regression(parent: SystemModelIR, parent_binary: Path, candidate: SystemModelIR, candidate_binary: Path, *,
               n: int = N_RECEPTIVENESS_PROBES, population: int = 24, generations: int = 12) -> Regression:
    """Guard 6: mean objective / slack shift on common design points and exact delta hypervolume (fixed seed)."""
    pts = sample_points(candidate, n, seed=0x5EED)
    p_res = run_simulator(parent_binary, {"cmd": "probe", "points": pts})["results"]
    c_res = run_simulator(candidate_binary, {"cmd": "probe", "points": pts})["results"]
    shifts = {**_mean_shift(p_res, c_res, "objectives"), **_mean_shift(p_res, c_res, "slacks")}
    req = {"cmd": "optimize", "seed": 0x5EED, "population": population, "generations": generations}
    hv_p = run_simulator(parent_binary, req).get("hypervolume")
    hv_c = run_simulator(candidate_binary, req).get("hypervolume")
    delta = (hv_c - hv_p) if isinstance(hv_p, (int, float)) and isinstance(hv_c, (int, float)) else None
    if delta is not None and not math.isfinite(delta):
        delta = None
    return Regression(delta, {k: v for k, v in shifts.items() if math.isfinite(v)}, hv_p, hv_c)
