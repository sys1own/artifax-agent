"""v1.5 P1-C (fractional-exponent / implicit-balance projection yield) and P2-1 (multi-objective frontier accuracy).

Zero tokens. P1-C is pure Python plus the zero-token dry compile; P2-1 builds a tiny synthetic simulator with the local Rust
toolchain and compares the certified frontier with an independent numpy brute-force grid.
"""
from __future__ import annotations

import copy

import numpy as np
import pytest

from artifax_agent.control.form_projection import (
    _fractional_base_hint,
    dimensional_repair_hint,
    form_guidance,
    preflight_form,
)
from artifax_agent.control.fsm import OPT_REQUEST
from artifax_agent.schemas.system_ir import CONSTRAINT, DESIGN_VAR, OBJECTIVE
from artifax_agent.sim.cargo_driver import build_simulator, run_simulator
from tests.artifax import synth
from tests.artifax.campaign import sweep

SWEEP = "PARAM_SWEEP_UNIVERSAL"
FIXED = "FIXED_POINT_STABILITY"


def _ok(form, target=SWEEP):
    assert preflight_form(form, target_id=target, deep=True) is None, preflight_form(form, target_id=target, deep=True)


def _why(form, target=SWEEP):
    msg = preflight_form(form, target_id=target, deep=True)
    assert msg, "the form must be rejected"
    return msg


# ------------------------------------------------------------------------------- guidance (the v1.4 contradiction)
def test_guidance_teaches_the_rational_exponent_rule_not_the_contradictory_dimensionless_base():
    for target in (SWEEP, FIXED):
        g = form_guidance(target)
        assert "keep the base of a fractional power dimensionless" not in g
        assert "K^(5/4)" in g and "dT_lo > 0" in g and "dimensionless" in g  # exp/ln need a dimensionless argument
    assert len(form_guidance(SWEEP)) < 2900  # the guidance stays concise (v1.7: +290 chars for the factoring rule)


# ------------------------------------------------------------------------------- fractional SI power fixture corpus
PARAMS_NAT = [("h_nat", "W/(m^2*K^(5/4))", "1.32")]
BOX_DT = [("dT", "K", "10", "60")]


@pytest.mark.parametrize("name,params,searched,formulas,conds,unit", [
    ("dimensional base ^1.25", PARAMS_NAT, BOX_DT, [("q", "W/m^2", "h_nat*dT^1.25")], [("q", "<=", "600")], "W/m^2"),
    ("dimensional base ^(5/4)", PARAMS_NAT, BOX_DT, [("q", "W/m^2", "h_nat*dT^(5/4)")], [("q", "<=", "600")], "W/m^2"),
    ("difference of two temperatures to 1.25", PARAMS_NAT + [("T_a", "K", "300")], [("T_b", "K", "310", "360")],
     [("q", "W/m^2", "h_nat*(T_b - T_a)^1.25")], [("q", "<=", "600")], "W/m^2"),
    ("negative rational exponent", [("r_nat", "m^2*K^(5/4)/W", "0.75")], BOX_DT,
     [("rq", "m^2*K/W", "r_nat*dT^(-0.25)")], [("rq", "<=", "0.5")], "m^2*K/W"),
    ("ln of a dimensionless ratio", [("c", "1", "2.0"), ("T0", "K", "300")], BOX_DT,
     [("s", "1", "c*ln(dT/T0)")], [("s", "<=", "0")], "1"),
    ("exp of alpha*dT with alpha in K^-1", [("c", "1", "2.0"), ("alpha", "K^-1", "0.004")], BOX_DT,
     [("s", "1", "c*exp(alpha*dT)")], [("s", "<=", "3")], "1"),
    ("kg^(1/2)/m coefficient (Sutton-Graves class)",
     [("k_sg", "kg^(1/2)/m", "1.7415e-4"), ("rho", "kg/m^3", "1.225"), ("Rn", "m", "0.5")], [("V", "m/s", "3000", "7000")],
     [("qdot", "W/m^2", "k_sg*(rho/Rn)^0.5*V^3")], [("qdot", "<=", "1e8")], "W/m^2"),
])
def test_fractional_power_forms_compile_and_certify(name, params, searched, formulas, conds, unit):
    _ok(sweep(f"fractional power corpus: {name}", params, searched, formulas, conds, unit))


def test_a_wrong_fractional_unit_is_rejected_with_the_rational_unit_hint():
    msg = _why(sweep("natural convection flux law", [("h_nat", "W/(m^2*K)", "1.32")], BOX_DT,
                     [("q", "W/m^2", "h_nat*dT^1.25")], [("q", "<=", "600")], "W/m^2"))
    assert "E_DIMENSIONAL_MISMATCH" in msg and "K^(5/4)" in msg and "matching unit" in msg


@pytest.mark.parametrize("fn", ["ln", "exp"])
def test_a_dimensional_transcendental_argument_is_rejected_with_a_deterministic_repair_hint(fn):
    msg = _why(sweep("transcendental law of a temperature difference", [("c", "1", "2.0")], BOX_DT,
                     [("s", "1", f"c*{fn}(dT)")], [("s", "<=", "9")], "1"))
    assert f"{fn}() requires dimensionless argument" in msg
    assert f"Hint: {fn}() takes a DIMENSIONLESS argument" in msg and "K^-1" in msg and "dT_ref" in msg


def test_hint_helpers_are_pure_and_silent_on_clean_diagnostics():
    assert dimensional_repair_hint("") == "" and dimensional_repair_hint("E_UNKNOWN_SYMBOL x") == ""
    assert "log() takes a DIMENSIONLESS" in dimensional_repair_hint("Function log() requires dimensionless argument, got (1)")
    assert "K^(5/4)" in dimensional_repair_hint("E_DIMENSIONAL_MISMATCH (equations:q)",
                                                {"formulas": [{"expr": "h*(Tb - Ta)^1.25"}]})
    assert dimensional_repair_hint("E_DIMENSIONAL_MISMATCH (equations:q)", {"formulas": [{"expr": "h*dT"}]}) == ""
    assert "POSITIVE lower bound" in _fractional_base_hint({"formulas": [{"expr": "h*(Tb - Ta)^1.25"}]})
    assert _fractional_base_hint({"formulas": [{"expr": "h*dT^2"}]}) == ""


# ------------------------------------------------------------------------------- implicit exp + T^4 balance corpus
FP_PARAMS = [{"name": "R0", "unit": "ohm", "value": "0.0004"}, {"name": "alpha", "unit": "K^-1", "value": "0.0039"},
             {"name": "T_ref", "unit": "K", "value": "293"}, {"name": "h_nat", "unit": "W/(m^2*K^(5/4))", "value": "1.32"},
             {"name": "A", "unit": "m^2", "value": "0.12"}, {"name": "eps", "unit": "1", "value": "0.8"},
             {"name": "sigma", "unit": "W/(m^2*K^4)", "value": "5.670374419e-8"}, {"name": "T_a", "unit": "K", "value": "300"},
             {"name": "G", "unit": "W/K", "value": "2.0"}]
BALANCE = ("0.001*((I^2*R0*(1 + alpha*(T_b - T_ref)) - h_nat*A*(T_b - T_a)^1.25 - eps*sigma*A*(T_b^4 - T_a^4))/G)")


def _fixed_point(expr, bound="400"):
    return {"schema_version": "invar.form.fixed_point.v1", "scientific_domain": "PHYSICS_THERMO",
            "problem_summary": "busbar temperature from a Joule, natural-convection and radiation balance",
            "parameters": copy.deepcopy(FP_PARAMS), "searched": [{"name": "I", "unit": "A", "low": "100", "high": "300"}],
            "unknowns": [{"name": "T_b", "unit": "K", "low": "300", "high": "700"}],
            "balances": [{"unknown": "T_b", "kind": "zero_balance", "expr": expr}], "formulas": [],
            "conditions": [{"lhs": "T_b", "op": "<=", "rhs": bound}], "claim_unit": "K",
            "source_quote": f"For every I in [100, 300] A there is a stable equilibrium T_b in [300, 700] K with T_b <= {bound} K"}


def test_coupled_busbar_balance_with_k_5_4_convection_and_t4_radiation_certifies_in_mode_b():
    _ok(_fixed_point(BALANCE), FIXED)


def test_busbar_balance_with_exp_resistivity_of_a_dimensionless_ratio_certifies():
    _ok(_fixed_point(BALANCE.replace("(1 + alpha*(T_b - T_ref))", "exp((T_b - T_ref)/T_ref)")), FIXED)


def test_busbar_balance_with_exp_of_a_dimensional_difference_is_rejected_with_the_hint():
    msg = _why(_fixed_point(BALANCE.replace("(1 + alpha*(T_b - T_ref))", "exp(T_b - T_ref)")), FIXED)
    assert "exp() takes a DIMENSIONLESS argument" in msg and "alpha*(T_b - T_a)" in msg


def test_busbar_balance_with_the_wrong_convection_coefficient_unit_is_rejected():
    form = _fixed_point(BALANCE)
    next(p for p in form["parameters"] if p["name"] == "h_nat")["unit"] = "W/(m^2*K)"
    assert "E_DIMENSIONAL_MISMATCH" in _why(form, FIXED)


# ------------------------------------------------------------------------------- P2-1: frontier accuracy
pytestmark_cargo = pytest.mark.cargo

LO = (1.2, 0.15, 1.0)
HI = (4.5, 0.45, 3.0)
REF = (60.0, 0.0)  # (mass, range): minimise mass, maximise range


def _np_model(v, d, l):
    mass = 8.0 + 3.2 * l * d * d + 1.4 * v * v + 0.9 * l
    power = 18.0 * v ** 3 * (0.4 + 0.8 * d * d / np.sqrt(l)) + 12.0 * v
    rng = 4.0e5 * (0.6 * d * np.sqrt(l)) / (power / 100.0 + 0.3 * v) * (1.0 - 0.08 * mass / 40.0)
    return mass, power, rng


def _hv2(mass, rng, ref=REF):
    """Exact 2-D dominated hypervolume of (min mass, max range) points against (ref_mass, ref_range)."""
    pts = sorted(zip(mass.tolist(), (-rng).tolist()))  # minimisation form
    area, best = 0.0, -ref[1]
    for m, f2 in pts:
        if m < ref[0] and f2 < best:
            area += (ref[0] - m) * (best - f2)
            best = f2
    return area


@pytest.mark.cargo
def test_certified_pareto_front_reaches_99_percent_of_the_brute_force_hypervolume(sim_target_dir, tmp_path):
    task = synth.task({"v": (LO[0], HI[0]), "d": (LO[1], HI[1]), "l": (LO[2], HI[2])},
                      {"mass": ("M", "MINIMIZE", REF[0]), "range": ("R", "MAXIMIZE", REF[1])},
                      {"power": ("P_tot", "<=", 90.0)}, task_id="hull_like_frontier")
    comp = synth.comp("hull", inputs={"v": (LO[0], HI[0]), "d": (LO[1], HI[1]), "l": (LO[2], HI[2])}, outputs={
        "M": "8 + 3.2*l*d^2 + 1.4*v^2 + 0.9*l",
        "P_tot": "18*v^3*(0.4 + 0.8*d^2/l^0.5) + 12*v",
        "R": "4e5*(0.6*d*l^0.5)/(P_tot/100 + 0.3*v)*(1 - 0.08*M/40)"})
    wires = [synth.wire(DESIGN_VAR, n, "hull", n) for n in ("v", "d", "l")]
    wires += [synth.wire("hull", "M", OBJECTIVE, "mass"), synth.wire("hull", "R", OBJECTIVE, "range"),
              synth.wire("hull", "P_tot", CONSTRAINT, "power")]
    ir = synth.system(task, [comp], wires)
    b = build_simulator(ir, tmp_path, target_dir=sim_target_dir)

    n = 60
    g = [np.linspace(LO[i], HI[i], n) for i in range(3)]
    V, D, L = np.meshgrid(*g, indexing="ij")
    mass, power, rng = _np_model(V, D, L)
    ok = power <= 90.0
    brute = _hv2(mass[ok], rng[ok])
    assert brute > 0

    ratios = []
    for seed in (1, 2, 3, 20260101):  # robust across seeds, not one lucky draw
        out = run_simulator(b.binary, {**OPT_REQUEST, "seed": seed})
        front = out["pareto"]
        assert front and len(front) <= 200
        m = np.array([p["objectives"]["mass"] for p in front])
        r = np.array([p["objectives"]["range"] for p in front])
        # independent re-evaluation: each reported design really is feasible and its objectives are what the law gives
        for p in front[:20]:
            dv = p["design"]
            mm, pp, rr = _np_model(dv["v"], dv["d"], dv["l"])
            assert pp <= 90.0 + 1e-6 and p["objectives"]["mass"] == pytest.approx(mm, rel=1e-9)
        ratios.append(_hv2(m, r) / brute)
    assert min(ratios) >= 0.99, ratios
    assert max(ratios) <= 1.01, ratios  # cannot beat the dense grid by more than its resolution
