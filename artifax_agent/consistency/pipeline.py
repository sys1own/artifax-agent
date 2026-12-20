"""Four-Level Bidirectional Consistency Gate pipeline (Layer 3, zero LLM).

`integrate` runs Level 1 -> 2 -> 3 (+ differential parity) -> Level 4 receptiveness/regression on a staged candidate
SystemModelIR; `supersede` first applies Strong-Replaceability Guards 1-3 and maps any Level 1-3 failure to
L4_SUPERSESSION_SUBGATE_FAILED:<code>. Every attempt yields a ConsistencyAuditReport sealed under tag 0x14; `as_gate`
turns an outcome into a TxStore gate callback so a rejected candidate rolls back without touching the active snapshot.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

from ..schemas.consistency import ConsistencyAuditReport, DomainGapEntry
from ..schemas.errors import ConsistencyGateError
from ..schemas.system_ir import CertifiedComponent, PortWire, SystemModelIR
from ..schemas.task_spec import TaskSpec
from ..sim.cargo_driver import build_simulator
from ..sim.coverage import compute_coverage, coverage_contraction
from ..storage.sealing import TAG_CONSISTENCY_AUDIT, seal_model
from .gate_l1_static import check_l1
from .gate_l2_domain import check_l2
from .gate_l3_physics import L3Outcome, check_l3
from .gate_l4_supersession import Regression, check_guards_1_2, receptiveness_audit, regression, swap_component

__all__ = ["GateOutcome", "integrate", "supersede", "seal_audit", "verify_audit_seal", "as_gate",
           "COVERAGE_CONTRACTION_CODE"]

COVERAGE_CONTRACTION_CODE = "L2_CERTIFIED_COVERAGE_CONTRACTION"


@dataclass
class GateOutcome:
    passed: bool
    code: str | None
    report: ConsistencyAuditReport
    candidate_ir: SystemModelIR | None
    binary: Path | None = None
    l2_class: str = "SKIPPED"
    gaps: tuple[DomainGapEntry, ...] = ()
    l3: L3Outcome | None = None
    regression: Regression | None = None
    details: dict[str, Any] = field(default_factory=dict)


def seal_audit(**fields: Any) -> ConsistencyAuditReport:
    summary = str(fields.pop("diagnostic_summary", ""))[:600]
    provisional = ConsistencyAuditReport(audit_blake3="0" * 64, diagnostic_summary=summary, **fields)
    return provisional.model_copy(update={"audit_blake3": seal_model(TAG_CONSISTENCY_AUDIT, provisional, "audit_blake3")})


def verify_audit_seal(report: ConsistencyAuditReport) -> bool:
    return seal_model(TAG_CONSISTENCY_AUDIT, report, "audit_blake3") == report.audit_blake3


def _finite(v: float | None) -> float | None:
    import math
    return v if v is not None and math.isfinite(v) else None


def _outcome(passed: bool, code: str | None, summary: str, *, candidate_id: str, supersedes: str | None,
             ir: SystemModelIR | None, l1: bool, l2_class: str = "SKIPPED", gaps=(), l3: L3Outcome | None = None,
             l4_passed: bool | None = None, recept: float | None = None, reg: Regression | None = None,
             details: dict | None = None) -> GateOutcome:
    report = seal_audit(
        candidate_component_id=candidate_id, supersedes_component_id=supersedes, l1_passed=l1, l2_overlap_class=l2_class,
        l2_domain_gap_report=tuple(gaps), l3_passed=bool(l3 and l3.result.passed),
        l3_max_observable_discrepancy=_finite(l3.max_discrepancy) if l3 else None,
        l3_max_conservation_residual=_finite(l3.max_conservation_residual) if l3 else None,
        l3_worst_witness={k: float(v) for k, v in (l3.worst_witness or {}).items()} if l3 and l3.worst_witness else None,
        diff_parity_max_rel_err=_finite(l3.diff.max_rel_err) if l3 and l3.diff else None,
        l4_passed=l4_passed, l4_scc_receptiveness_fraction=recept,
        l4_delta_hypervolume=_finite(reg.delta_hypervolume) if reg else None,
        l4_bias_shifts=dict(reg.bias_shifts) if reg else {}, error_code=code, diagnostic_summary=summary)
    return GateOutcome(passed, code, report, ir, l3.binary if l3 else None, l2_class, tuple(gaps), l3, reg,
                       details or {})


def integrate(candidate_ir: SystemModelIR, task: TaskSpec, candidate_id: str, *, workdir: Path,
              target_dir: Path | None = None, supersedes: str | None = None, parent_ir: SystemModelIR | None = None,
              parent_binary: Path | None = None, skip_l3: bool = False,
              allow_contraction: bool = False) -> GateOutcome:
    workdir = Path(workdir)
    common = dict(candidate_id=candidate_id, supersedes=supersedes, ir=candidate_ir)
    l1 = check_l1(candidate_ir, candidate_id, supersedes=supersedes)
    if not l1.passed:
        return _outcome(False, l1.code, l1.summary, l1=False, details=l1.details, **common)
    l2, l2_class, gaps = check_l2(candidate_ir, candidate_id)
    if not l2.passed:
        return _outcome(False, l2.code, l2.summary, l1=True, l2_class=l2_class, gaps=gaps, details=l2.details, **common)
    if skip_l3:
        return _outcome(True, None, f"L1-L2 passed ({l2_class}); L3 deferred", l1=True, l2_class=l2_class, gaps=gaps,
                        **common)
    l3 = check_l3(candidate_ir, candidate_id, task, build_dir=workdir / "candidate", oracle_dir=workdir / "candidate_oracle",
                  target_dir=target_dir, supersedes=supersedes, parent_ir=parent_ir)
    if not l3.result.passed:
        return _outcome(False, l3.result.code, l3.result.summary, l1=True, l2_class=l2_class, gaps=gaps, l3=l3,
                        details=l3.result.details, **common)
    rec = receptiveness_audit(candidate_ir, candidate_id, l3.binary)
    if rec.applicable and rec.fraction < 1.0:
        return _outcome(False, "L4_FEEDBACK_REPLACEABILITY_DEADLOCK",
                        f"SCC receptiveness {rec.converged}/{rec.probes}: {rec.failures[:1]}", l1=True,
                        l2_class=l2_class, gaps=gaps, l3=l3, l4_passed=False, recept=rec.fraction,
                        details={"failures": rec.failures}, **common)
    reg = None
    if parent_ir is not None and parent_ir.components:
        if parent_binary is None:
            parent_binary = build_simulator(parent_ir, workdir / "active", target_dir=target_dir).binary
        if not allow_contraction:
            # v1.5 P1-A: stacking a narrow-slice component on a working model silently shrinks the region the front speaks
            # for (live T2-r2: a [1.43, 1.55] m/s component left 0.5 % of a [1.2, 4.5] m/s box certified)
            parent_cov = compute_coverage(parent_ir, parent_binary, task=task)
            cand_cov = compute_coverage(candidate_ir, l3.binary, task=task)
            lost = coverage_contraction(parent_cov, cand_cov)
            if lost is not None:
                axes = "; ".join(f"{a['axis']} certified hull [{a['parent'][0]:.6g}, {a['parent'][1]:.6g}] -> "
                                 f"{('[%.6g, %.6g]' % tuple(a['candidate'])) if a['candidate'][0] is not None else 'empty'} "
                                 f"of declared [{a['task'][0]:.6g}, {a['task'][1]:.6g}]" for a in lost["shrunk_axes"])
                summary = (f"{candidate_id} contracts the certified design region (certified probes "
                           f"{lost['parent_box_fraction']:.1%} -> {lost['candidate_box_fraction']:.1%}, "
                           f"{lost['lost_fraction']:.1%} of the active region lost{'; ' + axes if axes else ''}). Do not stack "
                           "narrow-slice components: certify the component over the FULL union of the domain it must serve, or "
                           "supersede the component that restricts the design variables")
                return _outcome(False, COVERAGE_CONTRACTION_CODE, summary, l1=True, l2_class=l2_class, gaps=gaps, l3=l3,
                                l4_passed=False, recept=rec.fraction if rec.applicable else None,
                                details={"contraction": lost}, **common)
        reg = regression(parent_ir, parent_binary, candidate_ir, l3.binary)
    summary = (f"L1-L4 passed ({l2_class}; parity {l3.diff.status_parity}/{l3.diff.points}, "
               f"max rel err {l3.diff.max_rel_err:.2e}"
               + (f"; dHV {reg.delta_hypervolume:+.6g}" if reg and reg.delta_hypervolume is not None else "") + ")")
    return _outcome(True, None, summary, l1=True, l2_class=l2_class, gaps=gaps, l3=l3, l4_passed=True,
                    recept=rec.fraction if rec.applicable else None, reg=reg, **common)


def supersede(parent_ir: SystemModelIR, task: TaskSpec, new_comp: CertifiedComponent, old_id: str, *, cycle_id: int,
              workdir: Path, target_dir: Path | None = None, parent_binary: Path | None = None,
              extra_wires: Sequence[PortWire] = (), forced_by_refutation: bool = False) -> GateOutcome:
    cid = new_comp.component_id
    g = check_guards_1_2(parent_ir, new_comp, old_id, forced_by_refutation=forced_by_refutation)
    if not g.passed:
        return _outcome(False, g.code, g.summary, candidate_id=cid, supersedes=old_id, ir=None, l1=False,
                        l4_passed=False)
    candidate = swap_component(parent_ir, task, new_comp, old_id, cycle_id=cycle_id, extra_wires=extra_wires)
    out = integrate(candidate, task, cid, workdir=workdir, target_dir=target_dir, supersedes=old_id,
                    parent_ir=parent_ir, parent_binary=parent_binary, allow_contraction=forced_by_refutation)
    if out.passed or (out.code or "").startswith("L4_") or out.code == COVERAGE_CONTRACTION_CODE:
        return out
    code = f"L4_SUPERSESSION_SUBGATE_FAILED:{out.code}"
    fields = out.report.model_dump(exclude={"audit_blake3", "error_code", "l4_passed"})
    fields["l2_domain_gap_report"] = out.gaps
    out.report = seal_audit(**{**fields, "error_code": code, "l4_passed": False})
    out.code = code
    return out


def as_gate(outcome: GateOutcome) -> Callable[[SystemModelIR], None]:
    """TxStore gate callback: raises ConsistencyGateError (-> ROLLBACK) unless this outcome passed for that exact IR."""
    def gate(candidate: SystemModelIR) -> None:
        if not outcome.passed:
            raise ConsistencyGateError(outcome.code or "CONSISTENCY_REJECTED", outcome.report.diagnostic_summary)
        if outcome.candidate_ir is None or outcome.candidate_ir.model_blake3 != candidate.model_blake3:
            raise ConsistencyGateError("CONSISTENCY_AUDIT_STALE", "audit was computed for a different snapshot")
    return gate

