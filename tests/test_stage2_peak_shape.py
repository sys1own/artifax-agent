"""Offline tests (0 LLM calls): a `global_max` of a trajectory quantity over the swept box is a trajectory peak.

A live draw wrote "the largest |relative stroke| over the horizon, for every swept velocity" as
`global_max(abs(Delta_x))` with a box on the sweep parameter. The static global-extremum oracle cannot read a trajectory
(`E_UNCERTIFIED_GLOBAL_EXTREMUM`). For an ODE system that statement is exactly the `max` / `abs_max` trajectory functional
under a universal claim, so it is rewritten to that form; every inexact variant is left as written and still fails closed.
"""
from __future__ import annotations

import copy

import pytest

from hypo_verify.nl.assemble import AssemblyError, _trajectory_global_extrema, assemble_blueprint
from hypo_verify.nl.core_schema import IntentCore
from tests import edge5_cases as c
from tests.audit.authored import fn
from tests.test_edge5_fixes import _failure_text
from tests.test_edge_case_fixes import _outcome, _run

BOX = [dict(symbol="v0", low="0.5", high="3.0")]


def _draw3(**over):
    """The Stage-2 core of the third live draw: algebraic `v = d(x)/dt` echoes, `global_max` of `abs(Delta_x)` over a v0 box."""
    core = c.absorber_core()
    core["equations"] = [e for e in core["equations"] if e["name"] != "abs_stroke"]
    core["quantities"] = [q for q in core["quantities"] if q["name"] != "abs_Delta_x"]
    core["equations"] = [dict(name="state_def_v1", form="algebraic_explicit", lhs="v1", rhs="d(x1)/dt", solve_for="", guard="",
                              origin="derived"),
                         dict(name="state_def_v2", form="algebraic_explicit", lhs="v2", rhs="d(x2)/dt", solve_for="", guard="",
                              origin="derived"), *core["equations"]]
    f = fn("max_abs_Delta_x", "global_max", "abs(Delta_x)", "0.0", "10.0")
    f["box"] = copy.deepcopy(BOX)
    core["functionals"] = [f]
    core.update(over)
    return core


def _model(core):
    return IntentCore.model_validate(core)


def test_the_third_draws_global_max_of_a_trajectory_peak_certifies_like_the_plain_max_shapes(tmp_path):
    result = _run(c.ABSORBER_PROMPT, _draw3(), tmp_path)
    certificate, gates = _outcome(result)
    assert all(gates.values()), gates
    assert certificate["epistemic_verdict"] == "VERIFIED_FALSIFICATION"


def test_the_rewrite_is_an_abs_max_functional_without_a_box():
    notes: list[str] = []
    out = _trajectory_global_extrema(_model(_draw3()), notes)
    (f,) = out.functionals
    assert (f.op, f.target, f.box) == ("abs_max", "Delta_x", [])
    assert notes == ["trajectory_global_extremum_as_abs_max:max_abs_Delta_x"]


def test_a_declared_observable_target_becomes_a_plain_max():
    core = c.absorber_core()
    core["functionals"] = [dict(fn("peak", "global_max", "abs_Delta_x", "0.0", "10.0"), box=copy.deepcopy(BOX))]
    core["claims"][0]["lhs"] = "peak"
    (f,) = _trajectory_global_extrema(_model(core), []).functionals
    assert (f.op, f.target) == ("max", "abs_Delta_x")


def _unchanged(core, **kw):
    model = _model(core)
    notes: list[str] = []
    return _trajectory_global_extrema(model, notes) is model and notes == []


def test_a_sub_box_of_the_swept_range_is_not_rewritten():
    core = _draw3()
    core["functionals"][0]["box"] = [dict(symbol="v0", low="0.5", high="2.0")]
    assert _unchanged(core)


@pytest.mark.parametrize("op, rhs_side", [(">=", "lhs"), (">", "lhs")])
def test_a_claim_on_the_unfavourable_side_is_an_existential_statement_and_is_not_rewritten(op, rhs_side):
    core = _draw3()
    core["claims"][0]["op"] = op          # "the peak reaches at least c for SOME v0" is not "for every v0"
    assert _unchanged(core)


def test_an_existential_quantifier_is_not_rewritten():
    core = _draw3()
    core["claims"][0]["quantifier"] = "exists_domain"
    assert _unchanged(core)


def test_global_min_of_an_absolute_value_is_not_rewritten():
    core = _draw3()
    core["functionals"][0]["op"] = "global_min"
    core["claims"][0]["op"] = ">="
    assert _unchanged(core)


def test_a_static_global_extremum_keeps_the_oracle_path():
    # no ODE: nothing to rewrite, the certified global-optimisation route is untouched
    core = _draw3()
    core["equations"] = [e for e in core["equations"] if e["form"] != "ode"]
    assert _unchanged(core)


def test_a_target_that_is_not_a_declared_quantity_still_fails_closed(tmp_path):
    core = _draw3()
    core["functionals"][0]["target"] = "abs(Delta_x) + ghost"
    assert _unchanged(core)
    result = _run(c.ABSORBER_PROMPT, core, tmp_path)
    assert result.epistemic_verdict != "VERIFIED_FALSIFICATION"
    assert "E_UNCERTIFIED_GLOBAL_EXTREMUM" in _failure_text(result) or "E_SCHEMA" in _failure_text(result)


def test_a_bad_initial_value_still_fails_closed_under_the_rewritten_shape(tmp_path):
    core = _draw3()
    for q in core["quantities"]:
        if q["name"] == "v1":
            q["value_expr"] = "undeclared_var"
    result = _run(c.ABSORBER_PROMPT, core, tmp_path)
    assert result.epistemic_verdict != "VERIFIED_FALSIFICATION"
    assert "E_UNDEFINED_SYMBOL" in _failure_text(result)


def test_a_nonlinear_peak_target_is_rewritten_but_still_refused_downstream(tmp_path):
    core = _draw3()
    core["equations"] = [dict(e, rhs="(x2 - x1)**2") if e["lhs"] == "Delta_x" else e for e in core["equations"]]
    result = _run(c.ABSORBER_PROMPT, core, tmp_path)
    assert result.epistemic_verdict != "VERIFIED_FALSIFICATION"
