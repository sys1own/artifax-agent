"""M4: Four-Level Bidirectional Consistency Gate (L1 static/SI, L2 domain overlap, L3 physics, L4 supersession)."""
from __future__ import annotations

import math
from fractions import Fraction

import pytest

from artifax_agent.consistency.gate_l1_static import check_l1, exact_unit_conversion, normalize_wire_units
from artifax_agent.consistency.gate_l2_domain import check_l2
from artifax_agent.consistency.gate_l3_physics import check_l3, lhs_points
from artifax_agent.consistency.gate_l4_supersession import check_guards_1_2
from artifax_agent.consistency.pipeline import integrate, supersede, verify_audit_seal
from artifax_agent.schemas.system_ir import CONSTRAINT, DESIGN_VAR, OBJECTIVE, FidelityTier
from artifax_agent.schemas.task_spec import ConservationLawCheck, MonotonicityInvariant
from tests.artifax import synth
from tests.artifax.synth import comp, wire

PA, CP = synth.q7("Pa"), synth.q7("J/(kg*K)")


def _pressure_chain(dst_unit=("Pa", PA), scale=1.0):
    t = synth.task({"x": (0.0, 10.0)}, {"y": ("dst.y", "MAXIMIZE", 0.0)})
    src = comp("src", inputs={"x": (0.0, 10.0)}, outputs={"p": "x*2"}, units={"p": ("kPa", PA)})
    dst = comp("dst", inputs={"p": (0.0, 1e5)}, outputs={"y": "p"}, units={"p": dst_unit})
    wires = [wire(DESIGN_VAR, "x", "src", "x"), wire("src", "p", "dst", "p", scale=scale), wire("dst", "y", OBJECTIVE, "y")]
    return t, [src, dst], wires


# ------------------------------------------------------------------------------------------------- Level 1
def test_exact_rational_si_conversions():
    assert exact_unit_conversion("kPa", "Pa") == (Fraction(1000), Fraction(0))
    assert exact_unit_conversion("degC", "K") == (Fraction(1), Fraction(5463, 20))
    assert exact_unit_conversion("kJ/(kg*K)", "J/(kg*K)") == (Fraction(1000), Fraction(0))


def test_l1_scale_mismatch_is_repaired_by_exact_normalization():
    t, comps, wires = _pressure_chain()
    ir = synth.system(t, comps, wires)
    r = check_l1(ir, "dst")
    assert not r.passed and r.code == "L1_UNIT_SCALE_MISMATCH" and r.details["expected_scale"] == 1000.0
    fixed = synth.system(t, comps, normalize_wire_units(ir, ir.wires))
    assert check_l1(fixed, "dst").passed
    assert {w.wire_id: w.unit_scale for w in fixed.wires}["src.p->dst.p"] == 1000.0


def test_l1_dimension_unbound_and_duplicate_driver():
    t, comps, wires = _pressure_chain(dst_unit=("K", synth.q7("K")))
    assert check_l1(synth.system(t, comps, wires), "dst").code == "L1_UNIT_DIMENSION_MISMATCH"
    t, comps, wires = _pressure_chain()
    assert check_l1(synth.system(t, comps, [w for w in wires if w.dst_component != "dst"]), "dst").code == \
        "L1_UNBOUND_INPUT_PORT"
    a = comp("aa", inputs={"x": (0.0, 10.0)}, outputs={"z": "x"})
    b = comp("bb", inputs={"z": (0.0, 10.0)}, outputs={"y": "z"})
    t2 = synth.task({"x": (0.0, 10.0)}, {"y": ("bb.y", "MAXIMIZE", 0.0)})
    dup = [wire(DESIGN_VAR, "x", "aa", "x"), wire("aa", "z", "bb", "z"), wire(DESIGN_VAR, "x", "bb", "z"),
           wire("bb", "y", OBJECTIVE, "y")]
    assert check_l1(synth.system(t2, [a, b], dup), "bb").code == "L1_DUPLICATE_PORT_DRIVER"


@pytest.mark.parametrize("value,unit,ok", [(1200.0000011, "J/(kg*K)", True), (1200.0000013, "J/(kg*K)", False),
                                           (1.2, "kJ/(kg*K)", True), (1.2000013, "kJ/(kg*K)", False)])
def test_l1_global_constant_drift_lock(value, unit, ok):
    t = synth.task({"x": (0.0, 1.0)}, {"y": ("cc.y", "MAXIMIZE", 0.0)}, gconsts={"cp": (1200.0, "J/(kg*K)", CP)})
    c = comp("cc", inputs={"x": (0.0, 1.0)}, outputs={"y": "x*cp"}, consts={"cp": value}, units={"cp": (unit, CP)})
    ir = synth.system(t, [c], [wire(DESIGN_VAR, "x", "cc", "x"), wire("cc", "y", OBJECTIVE, "y")])
    r = check_l1(ir, "cc")
    assert r.passed is ok
    if not ok:
        assert r.code == "L1_CONSTANT_DRIFT_CONFLICT" and r.details["relative_drift"] > 1e-9
    assert check_l1(ir, "cc", supersedes="old").passed is ok  # the lock binds superseding components too


# ------------------------------------------------------------------------------------------------- Level 2
def _chain(box, expr="2*x", inputs2=None, outputs2=None):
    t = synth.task({"x": (0.0, 10.0)}, {"o": ("bb.o", "MAXIMIZE", 0.0)})
    a = comp("aa", inputs={"x": (0.0, 10.0)}, outputs={"y": expr, "w": "0 - x"})
    b = comp("bb", inputs=inputs2 or {"y": box}, outputs=outputs2 or {"o": "y"})
    wires = [wire(DESIGN_VAR, "x", "aa", "x"), wire("bb", "o", OBJECTIVE, "o")]
    wires += [wire("aa", n, "bb", n) for n in (inputs2 or {"y": box})]
    return synth.system(t, [a, b], wires)


def test_l2_full_coverage_on_certified_vault_pair(certified_pair):
    for cid in ("inlet", "combustor"):
        res, cls, gaps = check_l2(certified_pair, cid)
        assert res.passed and cls == "FULL_COVERAGE" and gaps == ()


def test_l2_partial_overlap_by_volume_reports_gap():
    res, cls, gaps = check_l2(_chain((0.0, 10.0)), "bb")
    assert res.passed and cls == "PARTIAL_OVERLAP"
    (g,) = gaps
    assert g.port_name == "y" and (g.reachable_lo, g.reachable_hi, g.covered_fraction) == pytest.approx((0.0, 20.0, 0.5))


def test_l2_partial_overlap_by_witness_and_vacuous_joint_box():
    res, cls, _ = check_l2(_chain((0.0, 0.4)), "bb")  # 2 % of the reachable interval, witness x in [0, 0.2]
    assert res.passed and cls == "PARTIAL_OVERLAP" and 0.0 <= res.details["witness"]["x"] <= 0.2
    # y = 2x in [19.8, 20] needs x >= 9.9 while w = -x in [-0.1, 0] needs x <= 0.1: each axis overlaps, jointly vacuous
    vac = _chain(None, inputs2={"y": (19.8, 20.0), "w": (-0.1, 0.0)}, outputs2={"o": "y + w"})
    res, cls, gaps = check_l2(vac, "bb")
    assert not res.passed and res.code == "L2_EMPTY_FEASIBLE_OVERLAP" and cls == "DISJOINT_OR_VACUOUS" and len(gaps) == 2


def test_l2_disjoint_and_transcendental_reachability():
    res, cls, gaps = check_l2(_chain((30.0, 40.0)), "bb")
    assert not res.passed and res.code == "L2_DISJOINT_VALIDITY_DOMAIN" and gaps[0].covered_fraction == 0.0
    res, cls, gaps = check_l2(_chain((1.0, math.exp(10.0) + 1), expr="exp(x)"), "bb")  # outward-rounded IntervalF64
    assert res.passed and cls == "FULL_COVERAGE"


def test_l2_feedback_inputs_are_left_to_the_runtime_monitor():
    ir = synth.coupled_system()
    res, cls, gaps = check_l2(ir, "loop_b")
    assert res.passed and cls == "PARTIAL_OVERLAP" and gaps[0].port_name == "ya" and "ya" in res.details["unbounded_inputs"]


# ------------------------------------------------------------------------------------------------- Level 3
def test_lhs_points_are_stratified(certified_pair):
    pts = lhs_points(certified_pair, 64)
    for j, d in enumerate(certified_pair.design_variables):
        strata = sorted(int((p[j] - d.lo) / (d.hi - d.lo) * 64) for p in pts)
        assert strata == list(range(64))


def test_l3_passes_and_reports_parity(certified_pair, sim_target_dir, tmp_path):
    from tests.artifax.test_m2_composition import _task
    out = check_l3(certified_pair, "combustor", _task(), build_dir=tmp_path / "b", oracle_dir=tmp_path / "o",
                   target_dir=sim_target_dir)
    assert out.result.passed and out.diff.status_parity == 32 and out.max_discrepancy is None


def test_l3_monotonicity_sign_violation(vault_bundles, sim_target_dir, tmp_path):
    from artifax_agent.composition.system_ir import auto_wire, build_system_ir
    from tests.artifax.test_m2_composition import _admit, _task
    ws, envs = vault_bundles
    comps = [_admit(ws, envs["inlet"], "inlet", "inlet").component,
             _admit(ws, envs["combustor"], "combustor", "combustor").component]
    for sign, ok in (("NON_POSITIVE", True), ("NON_NEGATIVE", False)):
        t = _task(monotonicity_invariants=(MonotonicityInvariant(output_tag="inlet.pid", input_tag="M0",
                                                                 expected_sign=sign),))
        ir = build_system_ir(t, comps, auto_wire(t, comps), snapshot_seq=0, parent_digest=None)
        out = check_l3(ir, "inlet", t, build_dir=tmp_path / "b", oracle_dir=tmp_path / sign, target_dir=sim_target_dir)
        assert out.result.passed is ok
        if not ok:
            v = out.result.details["violations"][0]
            assert out.result.code == "L3_MONOTONICITY_SIGN_VIOLATION" and v["derivative"] < 0


@pytest.mark.parametrize("kind,factor,ok", [("CARNOT_EFFICIENCY", 0.9, True), ("CARNOT_EFFICIENCY", 1.05, False),
                                            ("MASS_BALANCE", 1.0, True), ("MASS_BALANCE", 1.0 + 1e-8, False),
                                            ("SECOND_LAW_ENTROPY", 1.0, True), ("SECOND_LAW_ENTROPY", 0.999, False)])
def test_l3_conservation_and_thermodynamic_bounds(kind, factor, ok, sim_target_dir, tmp_path):
    f = repr(factor)
    eng = comp("eng", inputs={"th": (800.0, 1200.0), "tc": (280.0, 320.0)},
               outputs={"eta": f"{f}*(1 - tc/th)", "m_out": f"{f}*th", "s_out": f"{f}*(th/tc)"})
    law = {"CARNOT_EFFICIENCY": (("eng.th", "eng.tc"), ("eng.eta",)), "MASS_BALANCE": (("th",), ("eng.m_out",)),
           "SECOND_LAW_ENTROPY": (("eng.th",), ("eng.s_out",))}[kind]
    # entropy: s_in = th, s_out = factor*th/tc ... only the generation sign matters; build s_in so that s_out-s_in >= 0
    if kind == "SECOND_LAW_ENTROPY":
        eng = comp("eng", inputs={"th": (800.0, 1200.0), "tc": (280.0, 320.0)},
                   outputs={"s_in": "th/tc", "s_out": f"{f}*(th/tc) + (1 - {f})*0"})
        law = (("eng.s_in",), ("eng.s_out",))
    t = synth.task({"th": (800.0, 1200.0), "tc": (280.0, 320.0)}, {"eta": ("eng.eta", "MAXIMIZE", 0.0)},
                   conservation_laws=(ConservationLawCheck(law_id="law", kind=kind, inlet_ports=law[0],
                                                           outlet_ports=law[1]),))
    obj_port = "s_out" if kind == "SECOND_LAW_ENTROPY" else "eta"
    ir = synth.system(t, [eng], [wire(DESIGN_VAR, "th", "eng", "th"), wire(DESIGN_VAR, "tc", "eng", "tc"),
                                 wire("eng", obj_port, OBJECTIVE, "eta")])
    out = check_l3(ir, "eng", t, build_dir=tmp_path / "b", oracle_dir=tmp_path / "o", target_dir=sim_target_dir)
    assert out.result.passed is ok, out.result.summary
    if not ok:
        assert out.result.code == "L3_CONSERVATION_LAW_VIOLATED" and out.worst_witness is not None


# ------------------------------------------------------------------------------------------------- Level 4
def _vcp_combustor(cid="combustor_vcp", tier=FidelityTier.VARIABLE_PROPERTY_THERMO, box=(600.0, 1200.0), with_t4=True):
    k = synth.q7("K")
    outputs = {"T4": "T2 + 1500000/(1200 + 0.5*(T2 - 600))"} if with_t4 else {"T5": "T2"}
    return comp(cid, inputs={"T2": box}, outputs=outputs, tier=tier, units={"T2": ("K", k), "T4": ("K", k), "T5": ("K", k)})


def test_l4_guards_fidelity_and_port_subsumption(certified_pair):
    low = _vcp_combustor(tier=FidelityTier.CONSTANT_PROPERTY_0D)
    hi_parent = certified_pair.model_copy(update={"components": tuple(
        c.model_copy(update={"fidelity_tier": FidelityTier.SEMI_EMPIRICAL_CORRELATION}) if c.component_id == "combustor"
        else c for c in certified_pair.components)})
    r = check_guards_1_2(hi_parent, low, "combustor")
    assert r.code == "L4_FIDELITY_DOWNGRADE_FORBIDDEN"
    assert check_guards_1_2(hi_parent, low, "combustor", forced_by_refutation=True).passed
    r = check_guards_1_2(certified_pair, _vcp_combustor(with_t4=False), "combustor")
    assert r.code == "L4_PORT_SUBSUMPTION_BROKEN:$CONSTRAINT.t4_limit"


def test_l4_accepted_supersession_records_bias_shift(certified_pair, sim_target_dir, tmp_path):
    from tests.artifax.test_m2_composition import _task
    out = supersede(certified_pair, _task(), _vcp_combustor(), "combustor", cycle_id=3, workdir=tmp_path,
                    target_dir=sim_target_dir)
    assert out.passed, out.report.diagnostic_summary
    rep = out.report
    assert verify_audit_seal(rep) and rep.l1_passed and rep.l3_passed and rep.l4_passed
    assert rep.supersedes_component_id == "combustor" and rep.diff_parity_max_rel_err <= 1e-11
    ir = out.candidate_ir
    assert ir.parent_digest == certified_pair.model_blake3 and ir.snapshot_seq == 1
    assert ir.superseded_lineage == (("combustor", "combustor_vcp", 3),)
    assert any(w.src_component == "combustor_vcp" and w.dst_component == CONSTRAINT for w in ir.wires)
    # the variable-cp law predicts a cooler T4, so the liner slack grows; the inlet-only objective is unchanged
    assert rep.l4_bias_shifts["slack:t4_limit"] > 0 and abs(rep.l4_bias_shifts["recovery"]) < 1e-12
    assert rep.l4_delta_hypervolume == pytest.approx(0.0, abs=1e-12)
    assert not verify_audit_seal(rep.model_copy(update={"l4_passed": False}))


def test_l4_subgate_failure_is_wrapped(certified_pair, sim_target_dir, tmp_path):
    from tests.artifax.test_m2_composition import _task
    out = supersede(certified_pair, _task(), _vcp_combustor(box=(1500.0, 1800.0)), "combustor", cycle_id=3,
                    workdir=tmp_path, target_dir=sim_target_dir)
    assert not out.passed and out.code == "L4_SUPERSESSION_SUBGATE_FAILED:L2_DISJOINT_VALIDITY_DOMAIN"
    assert out.report.error_code == out.code and out.report.l4_passed is False and verify_audit_seal(out.report)


def test_integrate_skip_l3_for_static_screening(certified_pair, tmp_path):
    from tests.artifax.test_m2_composition import _task
    out = integrate(certified_pair, _task(), "inlet", workdir=tmp_path, skip_l3=True)
    assert out.passed and out.report.l2_overlap_class == "FULL_COVERAGE" and not out.report.l3_passed
