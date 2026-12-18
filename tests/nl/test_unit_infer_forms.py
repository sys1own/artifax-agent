"""Unit inference over every model form (PDE families, pools, recurrences, MC estimands, guards); claims never steer it."""
from __future__ import annotations

from hypo_verify.ir.units import parse_unit
from hypo_verify.nl import compile_blueprint
from hypo_verify.nl.contracts import IntentAxis, IntentBlueprint, IntentEquation, IntentFamily, IntentPool, IntentSymbol
from hypo_verify.nl.unit_infer import infer_unknown_units


def _sym(name, unit, role="parameter", value="1.0"):
    return IntentSymbol(name=name, role=role, unit=unit, value_expr=value, domain_low="", domain_high="", positivity="unspecified",
                        discrete_values=[], provenance="user_explicit", description=name)


def _eq(i, form, lhs, rhs, guard=""):
    return IntentEquation(id=i, form=form, lhs=lhs, rhs=rhs, solve_for="", regime_condition=guard, provenance="user_explicit")


def _bp(symbols, equations=(), families=(), pools=(), independent="t"):
    return IntentBlueprint(
        schema_version="invar.intent.v1", feasibility_verdict="OPTIMAL_DIRECT", question_kind="COMPUTE",
        scientific_domain="PHYSICS_THERMO", problem_summary="x", independent_var=independent, horizon_low="0", horizon_high="1",
        symbols=list(symbols), equations=list(equations), families=list(families), conservation_pools=list(pools), functionals=[],
        intent_items=[], analyses=[], assumptions_ledger=[], clarification_needed=[])


def _dim(u):
    return tuple(parse_unit(u).dim)


def _got(inf, name):
    return dict(inf.inferred).get(name)


def _axis(length="L", coord="x"):
    return IntentAxis(length_symbol=length, coordinate_symbol=coord, grid_points=8, bc_low_kind="dirichlet", bc_low_value="0",
                      bc_high_kind="dirichlet", bc_high_value="0")


def test_pde_family_diffusivity_is_length_squared_per_time():
    bp = _bp([_sym("t", "s", "independent"), _sym("u", "K", "state"), _sym("L", "m", "constant"), _sym("x", "m", "independent"),
              _sym("alpha", "unknown")],
             families=[IntentFamily(id="heat", state_name="u", rhs_expr="alpha * lap(u)", axes=[_axis()])])
    assert _dim(_got(infer_unknown_units(bp), "alpha")) == _dim("m^2/s")


def test_pde_family_advection_speed_uses_the_first_derivative():
    bp = _bp([_sym("t", "s", "independent"), _sym("u", "K", "state"), _sym("L", "m", "constant"), _sym("x", "m", "independent"),
              _sym("c", "unknown")],
             families=[IntentFamily(id="adv", state_name="u", rhs_expr="-c * ddx(u)", axes=[_axis()])])
    assert _dim(_got(infer_unknown_units(bp), "c")) == _dim("m/s")


def test_conservation_pool_total_fixes_an_unknown_member_dimension():
    bp = _bp([_sym("t", "s", "independent"), _sym("A", "mol", "state"), _sym("B", "mol", "state"), _sym("Tot", "unknown", "constant")],
             pools=[IntentPool(id="pool", members=["A", "B"], coefficients=["1", "1"], total_expr="Tot")])
    assert _dim(_got(infer_unknown_units(bp), "Tot")) == _dim("mol")


def test_discrete_recurrence_with_lags():
    bp = _bp([_sym("n", "1", "independent"), _sym("y", "m", "state"), _sym("g", "unknown")],
             equations=[_eq("rec", "discrete_recurrence", "y[n]", "y[n-1] + g * y[n-1]")])
    assert _dim(_got(infer_unknown_units(bp), "g")) == _dim("1")
    bp2 = _bp([_sym("n", "1", "independent"), _sym("y", "m", "state"), _sym("h", "unknown"), _sym("w", "N", "parameter")],
              equations=[_eq("rec", "discrete_recurrence", "y[n]", "y[n-1] + h * w")])
    assert _dim(_got(infer_unknown_units(bp2), "h")) == _dim("m/N")


def test_monte_carlo_estimand_draws_are_dimensionless():
    bp = _bp([_sym("t", "s", "independent"), _sym("mu", "V", "parameter"), _sym("s", "unknown"), _sym("z", "V", "output_metric")],
             equations=[_eq("mc", "monte_carlo_estimand", "z", "mu + s * rand_normal01()")])
    assert _dim(_got(infer_unknown_units(bp), "s")) == _dim("V")


def test_regime_guard_relates_both_sides_of_each_comparison():
    bp = _bp([_sym("t", "s", "independent"), _sym("tau", "unknown"), _sym("q", "mM", "state"), _sym("k", "1/s")],
             equations=[_eq("on", "ode", "d(q)/dt", "-k * q", guard="t < tau and tau > 0")])
    assert _dim(_got(infer_unknown_units(bp), "tau")) == _dim("s")


def test_unparseable_guard_clauses_add_no_constraint():
    bp = _bp([_sym("t", "s", "independent"), _sym("tau", "unknown"), _sym("q", "mM", "state"), _sym("k", "1/s")],
             equations=[_eq("on", "ode", "d(q)/dt", "-k * q", guard="not (t < tau)")])
    assert infer_unknown_units(bp).inferred == ()


def test_inconsistent_family_and_pool_constraints_fail_closed():
    bp = _bp([_sym("t", "s", "independent"), _sym("A", "mol", "state"), _sym("B", "mol", "state"), _sym("L", "m", "constant"),
              _sym("Tot", "unknown", "constant")],
             equations=[_eq("tot_len", "algebraic_explicit", "Tot", "2 * L")],
             pools=[IntentPool(id="pool", members=["A", "B"], coefficients=["1", "1"], total_expr="Tot")])
    inf = infer_unknown_units(bp)
    assert inf.inferred == () and any(n.startswith("dimensional_inference_contradiction") for n in inf.ledger_notes)


def test_claims_never_steer_inference_and_a_mismatching_claim_stays_a_hard_error():
    # `tau` is only constrained by the claim, so it must stay unknown (E_UNIT_UNKNOWN), never be solved to make the claim typecheck.
    from tests.nl.core_fixtures import TINY_PROMPT, q, tiny_core
    from tests.nl.test_unit_infer import _bp as core_bp

    core = tiny_core()
    core["quantities"] += [q("tau", "unknown", "parameter", "2.0")]
    core["claims"][0].update(lhs="q_min", op=">=", rhs="1.0 * tau")
    inf = infer_unknown_units(core_bp(core))
    assert "tau" not in dict(inf.inferred)
    res = compile_blueprint(inf.blueprint, mode="research", user_prompt=TINY_PROMPT)
    assert not res.ok
