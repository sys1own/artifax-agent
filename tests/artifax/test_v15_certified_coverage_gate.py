"""v1.5 P1-A: certified-region coverage gate (zero tokens; builds tiny synthetic simulators with the local Rust toolchain).

Reproduces the v1.4 live finding T2-r2: the declared velocity box is [1.2, 4.5] m/s, the main component is certified on
[1.5, 4.0] and an LLM-added narrow slice on [1.43, 1.55] leaves only [1.5, 1.55] certified, yet the run reported
PARETO_CONVERGED_CERTIFIED with "Open Bottlenecks: None" because extrapolation alerts only surface near-boundary designs whose
objective gain is <= 1 %.
"""
from __future__ import annotations

import pytest

from artifax_agent.consistency.pipeline import COVERAGE_CONTRACTION_CODE, integrate, supersede
from artifax_agent.control.bottleneck import DOMINANCE_GAIN, certified_front, rank_bottlenecks
from artifax_agent.control.fsm import OPT_REQUEST
from artifax_agent.control.termination import TerminationState, evaluate_termination
from artifax_agent.docs_writer.dossier import DossierData, render_dossier
from artifax_agent.schemas.system_ir import CONSTRAINT, DESIGN_VAR, OBJECTIVE
from artifax_agent.sim.cargo_driver import build_simulator, run_simulator
from artifax_agent.sim.coverage import compute_coverage, coverage_contraction
from tests.artifax import synth

pytestmark = pytest.mark.cargo

BOX = (1.2, 4.5)


def _task():
    return synth.task({"v": BOX}, {"range": ("R", "MAXIMIZE", 0.0)}, {"power": ("P_tot", "<=", 220.0)},
                      task_id="auv_cert_coverage")


def _main(lo=1.5, hi=4.0, cid="main"):
    # P = 20 v^3 <= 220 W  <=>  v <= 2.224 m/s ; range 5e4 / v^2 is best at the LOW end of the box
    return synth.comp(cid, inputs={"v": (lo, hi)}, outputs={"P_tot": "20*v^3", "R": "50000/v^2"})


def _narrow(lo=1.43, hi=1.55, cid="narrow_slice"):
    return synth.comp(cid, inputs={"v": (lo, hi)}, outputs={"P_aux": "v + 1"})


def _ir(task, comps, extra=(), seq=0, parent=None):
    main = next(c.component_id for c in comps if "P_tot" in {p.name for p in c.ports})
    wires = [synth.wire(DESIGN_VAR, "v", c.component_id, "v") for c in comps]
    wires += [synth.wire(main, "R", OBJECTIVE, "range"), synth.wire(main, "P_tot", CONSTRAINT, "power")] + list(extra)
    return synth.system(task, comps, wires, seq=seq, parent=parent)


@pytest.fixture(scope="module")
def sliver(sim_target_dir, tmp_path_factory):
    task = _task()
    ir = _ir(task, [_main(), _narrow()])
    b = build_simulator(ir, tmp_path_factory.mktemp("sliver"), target_dir=sim_target_dir)
    opt = run_simulator(b.binary, OPT_REQUEST)
    front = certified_front(opt)
    cov = compute_coverage(ir, b.binary, task=task, front=front)
    return task, ir, b.binary, opt, front, cov


# ------------------------------------------------------------------------------------------- measurement
def test_the_certified_region_of_the_t2r2_shape_is_measured_as_a_sliver(sliver):
    task, ir, binary, opt, front, cov = sliver
    assert front, "the optimizer still finds a certified front inside the sliver (that is the v1.4 failure mode)"
    ax = cov.axes[0]
    assert ax.cert_lo >= 1.5 - 1e-9 and ax.cert_hi <= 1.55 + 1e-9, ax
    assert cov.box_fraction < 0.03 and ax.ratio < 0.03
    assert (ax.task_lo, ax.task_hi) == BOX
    assert ax.uncovered and ax.uncovered[0][0] == pytest.approx(1.2) and ax.uncovered[-1][1] == pytest.approx(4.5)
    # the constraint-feasible designs of the box are v in [1.2, 2.224]; almost all lie outside the certified sliver
    assert cov.feasible > 100 and cov.feasible_fraction < 0.2 and not cov.ok
    keys = {(b["component_id"], b["port_name"]) for b in cov.breaches}
    assert ("main", "v") in keys and ("narrow_slice", "v") in keys


def test_v14_defect_no_b2_without_coverage_but_global_b2_fires_with_it(sliver):
    task, ir, binary, opt, front, cov = sliver
    alerts = opt.get("extrapolation_alerts") or []
    # v1.4 behaviour: alerts only report near-boundary designs; none clears the 1 % dominance gain, so no B2 and no gate
    old = rank_bottlenecks(task, ir, opt=opt)
    assert not [b for b in old if b.tier == 2], (alerts, old)
    new = rank_bottlenecks(task, ir, opt=opt, coverage=cov.to_dict())
    b2 = [b for b in new if b.tier == 2]
    assert b2 and all(b.intent == "EXTEND_VALIDITY_DOMAIN" for b in b2)
    by_key = {b.bottleneck_id: b for b in b2}
    top = by_key["B2:main.v"].detail
    assert (top["certified_lo"], top["certified_hi"]) == (1.5, 4.0)
    assert top["needed_lo"] <= 1.25 and top["needed_hi"] >= 2.0  # the feasible uncovered designs reach the declared floor
    assert top["reason"] == "CERTIFIED_COVERAGE_GAP" and top["design_needed"]["v"][0] <= 1.25
    assert any(a["name"] == "v" and a["cert_lo"] >= 1.5 for a in top["axes"])
    assert "re-certify over that whole range" in by_key["B2:main.v"].summary
    assert new[0].tier == 2  # outranks every closure-level bottleneck: this must be fixed before convergence is possible


def _plateau_state(task, front, **kw):
    return TerminationState(task=task, closure_complete=True, front=front, hv_history=[1.0] * 12, **kw)


def test_pareto_convergence_is_blocked_until_coverage_meets_the_gate(sliver):
    task, ir, binary, opt, front, cov = sliver
    verdict, _ = evaluate_termination(_plateau_state(task, front))
    assert verdict == "PARETO_CONVERGED_CERTIFIED"  # the v1.4 behaviour: a plateau over the sliver converged
    n_b2 = sum(1 for b in rank_bottlenecks(task, ir, opt=opt, coverage=cov.to_dict()) if b.tier == 2)
    assert evaluate_termination(_plateau_state(task, front, dominating_alerts=n_b2))[0] is None
    assert evaluate_termination(_plateau_state(task, front, coverage_ok=cov.ok))[0] is None  # gate alone is enough
    # the gate is not a veto: with coverage satisfied the same plateau converges again
    assert evaluate_termination(_plateau_state(task, front, coverage_ok=True))[0] == "PARETO_CONVERGED_CERTIFIED"


def test_dossier_discloses_certified_coverage_instead_of_open_bottlenecks_none(sliver):
    task, ir, binary, opt, front, cov = sliver
    text = render_dossier(DossierData(task=task, ir=ir, verdict="PARETO_CONVERGED_CERTIFIED", verdict_reason="x",
                                      cycle_id=3, front=front[:3], coverage=cov.to_dict()))
    assert "### Certified Design-Space Coverage" in text
    assert "| v | [1.2, 4.5] | [1.5" in text and "FAILED" in text
    assert "WARNING: this verdict was recorded with certified coverage below the gate" in text
    pending = render_dossier(DossierData(task=task, ir=ir, verdict=None, verdict_reason="", cycle_id=2, front=front[:3],
                                         coverage=cov.to_dict(),
                                         bottlenecks=[b.to_dict() for b in rank_bottlenecks(
                                             task, ir, opt=opt, coverage=cov.to_dict())]))
    assert "B2:main.v" in pending and "\nNone.\n" not in pending.split("## 7.")[1]
    unmeasured = render_dossier(DossierData(task=task, ir=ir, verdict=None, verdict_reason="", cycle_id=2, front=front[:3]))
    assert "Not measured for the active model snapshot" in unmeasured


# ------------------------------------------------------------------------------------- the anti-gaming side
def test_full_coverage_and_provably_infeasible_uncovered_boxes_pass_the_gate(sim_target_dir, tmp_path):
    task = _task()
    # certified on the WHOLE declared box
    full = _ir(task, [_main(1.2, 4.5)])
    b = build_simulator(full, tmp_path / "full", target_dir=sim_target_dir)
    cov = compute_coverage(full, b.binary, task=task)
    assert cov.ok and cov.box_fraction == 1.0 and cov.axes[0].ratio == pytest.approx(1.0, abs=2e-3) and not cov.breaches
    # certified only on [1.2, 2.5]: everything above is infeasible by the locked power cap (20 v^3 <= 220 <=> v <= 2.224)
    infeasible_tail = _ir(task, [_main(1.2, 2.5)])
    b2 = build_simulator(infeasible_tail, tmp_path / "tail", target_dir=sim_target_dir)
    cov2 = compute_coverage(infeasible_tail, b2.binary, task=task)
    assert cov2.box_fraction < 0.5 and cov2.feasible > 0 and cov2.feasible_fraction == 1.0 and cov2.ok
    opt2 = run_simulator(b2.binary, OPT_REQUEST)
    assert not [x for x in rank_bottlenecks(task, infeasible_tail, opt=opt2, coverage=cov2.to_dict()) if x.tier == 2]
    # an unmeasurable coverage report never blocks (it is disclosed as NOT MEASURED instead)
    assert not [x for x in rank_bottlenecks(task, infeasible_tail, opt=opt2,
                                            coverage={"error": "ToolchainError: x", "ok": False}) if x.tier == 2]


# ------------------------------------------------------------------------- L2_CERTIFIED_COVERAGE_CONTRACTION
def test_stacking_a_narrow_slice_on_a_covering_model_is_rejected(sim_target_dir, tmp_path):
    task = _task()
    parent = _ir(task, [_main(1.2, 4.5)])
    pbin = build_simulator(parent, tmp_path / "parent", target_dir=sim_target_dir).binary
    narrow = _narrow()
    cand = _ir(task, [_main(1.2, 4.5), narrow], seq=1, parent=parent.model_blake3)
    out = integrate(cand, task, narrow.component_id, workdir=tmp_path / "gate", target_dir=sim_target_dir,
                    parent_ir=parent, parent_binary=pbin)
    assert not out.passed and out.code == COVERAGE_CONTRACTION_CODE == "L2_CERTIFIED_COVERAGE_CONTRACTION"
    assert "FULL union" in out.report.diagnostic_summary and "narrow-slice" in out.report.diagnostic_summary
    assert out.details["contraction"]["shrunk_axes"][0]["axis"] == "v"
    # a non-contracting auxiliary component (certified on the whole box) is accepted
    wide = _narrow(1.2, 4.5, cid="wide_aux")
    ok = integrate(_ir(task, [_main(1.2, 4.5), wide], seq=1, parent=parent.model_blake3), task, "wide_aux",
                   workdir=tmp_path / "gate2", target_dir=sim_target_dir, parent_ir=parent, parent_binary=pbin)
    assert ok.passed, ok.code


def test_superseding_with_a_narrower_box_is_rejected_unless_forced_by_refutation(sim_target_dir, tmp_path):
    task = _task()
    parent = _ir(task, [_main(1.2, 4.5)])
    pbin = build_simulator(parent, tmp_path / "parent", target_dir=sim_target_dir).binary
    narrower = _main(1.5, 4.0, cid="main_v2")
    out = supersede(parent, task, narrower, "main", cycle_id=2, workdir=tmp_path / "g", target_dir=sim_target_dir,
                    parent_binary=pbin)
    assert not out.passed and out.code == COVERAGE_CONTRACTION_CODE
    forced = supersede(parent, task, narrower, "main", cycle_id=2, workdir=tmp_path / "g2", target_dir=sim_target_dir,
                       parent_binary=pbin, forced_by_refutation=True)
    assert forced.passed, forced.code
    widened = supersede(_ir(task, [_main(1.5, 4.0)]), task, _main(1.2, 4.5, cid="main_wide"), "main", cycle_id=2,
                        workdir=tmp_path / "g3", target_dir=sim_target_dir)
    assert widened.passed, widened.code  # extending the certified box is exactly what B2 asks for


def test_contraction_helper_is_symmetric_and_sampling_noise_free(sliver, sim_target_dir, tmp_path):
    task, ir, binary, opt, front, cov = sliver
    assert coverage_contraction(cov, cov) is None
    full = _ir(task, [_main(1.2, 4.5)])
    fb = build_simulator(full, tmp_path / "f", target_dir=sim_target_dir).binary
    fcov = compute_coverage(full, fb, task=task)
    assert coverage_contraction(fcov, cov) is not None and coverage_contraction(cov, fcov) is None


def test_gate_constant_tolerances_are_sane():
    assert 0.0 < DOMINANCE_GAIN <= 0.05


# ------------------------------------------------------------------------------------------- live log projection
def test_the_coverage_diagnostic_projects_to_a_friendly_log_line_and_errors_are_dropped():
    from artifax_agent.web.log_projector import ProjectorContext, project_event
    ctx = ProjectorContext(project_id="p")
    ev = {"kind": "CERTIFIED_COVERAGE", "ts": "2026-01-01T00:00:00Z", "cycle": 3, "box_fraction": 0.0156,
          "feasible_fraction": 0.05, "ok": False, "error": None}
    [frame] = project_event(ev, ctx)
    assert "1.6% of the design box" in repr(frame) and "extending the validity domain" in repr(frame)
    assert project_event({**ev, "error": "boom"}, ctx) == []
    assert project_event({**ev, "box_fraction": None}, ctx) == []
