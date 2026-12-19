"""Offline denominator diagnosis, factorization, and simulator parity regressions."""
from __future__ import annotations

import itertools

import pytest

from artifax_agent.composition.system_ir import build_system_ir
from artifax_agent.control.form_projection import (
    DenominatorProbe,
    FormDiagnostic,
    preflight_form,
    probe_denominators,
    render_repair_feedback,
)
from artifax_agent.schemas.system_ir import DESIGN_VAR, OBJECTIVE
from artifax_agent.sim.cargo_driver import build_simulator
from artifax_agent.sim.differential import differential_check
from artifax_agent.sim.py_oracle import write_oracle
from hypo_verify.api.embedded import run_structured_fastpath
from tests.artifax import synth

SWEEP = "PARAM_SWEEP_UNIVERSAL"
BOX = {"b": (0.03, 0.1), "h": (0.04, 0.14), "tw": (0.0005, 0.01), "tf": (0.0005, 0.015)}


def _form(*, factored: bool, tw=(0.0005, 0.01), tf=(0.0005, 0.015), bound="1e12") -> dict:
    formulas = []
    if factored:
        formulas.extend([
            {"name": "b_in", "unit": "m", "expr": "b - 2*tw"},
            {"name": "h_in", "unit": "m", "expr": "h - 2*tf"},
            {"name": "denom", "unit": "m^4",
             "expr": "2*tw*h^3 + 2*tf*b_in*(h^2 + h*h_in + h_in^2)"},
        ])
    else:
        formulas.append({"name": "denom", "unit": "m^4",
                         "expr": "b*h^3 - (b - 2*tw)*(h - 2*tf)^3"})
    formulas.append({"name": "sigma", "unit": "Pa", "expr": "6*F*L*h/denom"})
    return {
        "schema_version": "invar.form.sweep.v1",
        "scientific_domain": "PHYSICS_THERMO",
        "problem_summary": "hollow rectangular section stress",
        "quantifier": "forall_domain",
        "parameters": [
            {"name": "F", "unit": "N", "value": "800"},
            {"name": "L", "unit": "m", "value": "2"},
        ],
        "searched": [
            {"name": "b", "unit": "m", "low": "0.03", "high": "0.1"},
            {"name": "h", "unit": "m", "low": "0.04", "high": "0.14"},
            {"name": "tw", "unit": "m", "low": str(tw[0]), "high": str(tw[1])},
            {"name": "tf", "unit": "m", "low": str(tf[0]), "high": str(tf[1])},
        ],
        "formulas": formulas,
        "extrema": [],
        "conditions": [{"lhs": "sigma", "op": "<=", "rhs": str(bound)}],
        "claim_unit": "Pa",
        "source_quote": (
            f"For every b in [0.03, 0.1] m, h in [0.04, 0.14] m, tw in [{tw[0]}, {tw[1]}] m, "
            f"tf in [{tf[0]}, {tf[1]}] m, sigma <= {bound} Pa"
        ),
    }


def _corner_max_stress() -> float:
    maximum = 0.0
    for b, h, tw, tf in itertools.product(*BOX.values()):
        b_in, h_in = b - 2 * tw, h - 2 * tf
        denom = 2 * tw * h**3 + 2 * tf * b_in * (h**2 + h * h_in + h_in**2)
        maximum = max(maximum, 6 * 800 * 2 * h / denom)
    return maximum


def test_unfactored_denominator_is_classified_as_interval_dependency() -> None:
    form = _form(factored=False)
    problem = preflight_form(form, target_id=SWEEP, deep=True)
    probe = probe_denominators(form, "sigma")
    assert isinstance(problem, FormDiagnostic) and problem.code == "DERIVED_DOMAIN_UNBOUNDED"
    assert isinstance(probe, DenominatorProbe) and probe.diagnosis == "INTERVAL_DEPENDENCY_OVERAPPROXIMATION"
    assert problem.diagnosis == probe.diagnosis
    assert probe.worst.minimum > 0
    assert probe.worst.points == 17
    assert set(probe.worst.point) == set(BOX)
    assert "sampled min" in problem and "SUM of strictly positive terms" in problem
    assert "A(x) - B(x)" in problem and "x_outer = x_inner + delta" in problem
    assert probe.worst.expression == "denom" and probe.worst.formula_expression.startswith("b*h^3")
    feedback = render_repair_feedback(problem)
    assert len(feedback) <= 1400 and str(problem) in feedback and problem.diagnosis in feedback


def test_denominator_with_a_sampled_sign_change_is_classified_as_a_pole() -> None:
    form = _form(factored=False, tw=(0.0005, 0.05), tf=(0.0005, 0.05))
    problem = preflight_form(form, target_id=SWEEP, deep=True)
    probe = probe_denominators(form, "sigma")
    assert isinstance(problem, FormDiagnostic) and problem.code == "DERIVED_DOMAIN_UNBOUNDED"
    assert isinstance(probe, DenominatorProbe) and probe.diagnosis == "DENOMINATOR_POLE"
    assert probe.worst.minimum <= 0 <= probe.worst.maximum
    assert probe.worst.pole_point is not None and probe.worst.pole_value is not None
    assert "DENOMINATOR_POLE" in problem and "genuine zero/sign change" in problem
    assert "tw=" in problem and "tf=" in problem


def test_probe_returns_none_for_unparseable_inputs_and_never_samples_more_than_sixty_four_points() -> None:
    malformed = _form(factored=False)
    malformed["parameters"][0]["value"] = "not numeric"
    assert probe_denominators(malformed, "sigma") is None

    names = [f"x{i}" for i in range(6)]
    many_dimensional = {
        "parameters": [],
        "searched": [{"name": name, "low": "1", "high": "2"} for name in names],
        "formulas": [{"name": "ratio", "expr": f"1/({' + '.join(names)})"}],
    }
    probe = probe_denominators(many_dimensional, "ratio")
    assert isinstance(probe, DenominatorProbe) and probe.worst.points == 64

    with_balance = {
        "parameters": [],
        "searched": [{"name": "x", "low": "1", "high": "2"}],
        "balances": [{"unknown": "root", "kind": "fixed_point_map", "expr": "x + 1"}],
        "formulas": [{"name": "ratio", "expr": "1/root"}],
    }
    balance_probe = probe_denominators(with_balance, "ratio")
    assert isinstance(balance_probe, DenominatorProbe) and balance_probe.worst.minimum == 2.0


def test_factored_law_certifies_in_mode_b_and_matches_the_offline_simulator(tmp_path, sim_target_dir) -> None:
    bound = f"{_corner_max_stress() * 1.1:.0f}"
    form = _form(factored=True, bound=bound)
    assert preflight_form(form, target_id=SWEEP, deep=True) is None
    out = run_structured_fastpath(form, workspace_root=tmp_path / "falsum", allow_bounded_repair=False)
    assert out["verdict"] == "VERIFIED_DISCOVERY"
    assert out.get("llm_telemetry", {}).get("total_calls", 0) == 0

    component = synth.comp(
        "section_map",
        inputs={name: BOX[name] for name in BOX},
        consts={"F": 800.0, "L": 2.0},
        outputs={
            "b_in": "b - 2*tw",
            "h_in": "h - 2*tf",
            "denom": "2*tw*h^3 + 2*tf*b_in*(h^2 + h*h_in + h_in^2)",
            "sigma": "6*F*L*h/denom",
        },
    )
    task = synth.task(
        {name: BOX[name] for name in BOX},
        {"stress": ("section_map.sigma", "MAXIMIZE", float(bound))},
    )
    wires = [synth.wire(DESIGN_VAR, name, component.component_id, name) for name in BOX]
    wires.append(synth.wire(component.component_id, "sigma", OBJECTIVE, "stress"))
    ir = build_system_ir(task, [component], wires, snapshot_seq=0, parent_digest=None)
    simulator = build_simulator(ir, tmp_path / "simulator", target_dir=sim_target_dir)
    parity = differential_check(ir, simulator.binary, write_oracle(ir, tmp_path / "oracle"))
    assert parity.passed and parity.status_parity == 32
    assert parity.max_err_algebraic == pytest.approx(0.0, abs=1e-12)
