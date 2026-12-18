"""M1 gate: `IntentCore` -> `IntentBlueprint` deterministic assembly (hypo_verify/nl/assemble.py)."""
from __future__ import annotations

import copy

import pytest

from hypo_verify.nl import compile_blueprint
from hypo_verify.nl.assemble import AssemblyError, assemble_blueprint, assembled_claim_records, distribution_to_sampler
from hypo_verify.nl.contracts import IntentBlueprint, blueprint_from_wire, to_portable_wire_schema
from hypo_verify.nl.core_schema import IntentCore, intent_core_from_wire, is_intent_core_payload
from hypo_verify.nl.fidelity import compute_claim_lock
from tests.fixtures.nl.golden_blueprints import ALL

_ROLE_BACK = {"constant": "parameter", "parameter": "sweep_param", "state": "state", "independent": "independent_var",
              "auxiliary": "derived", "output_metric": "observable", "input_signal": "input_signal"}


def core_from_blueprint(bp: IntentBlueprint) -> dict:
    """Reverse map of a golden v1 blueprint: keep the scientific intent, drop ids/ledger/provenance links."""
    return dict(
        schema_version="invar.intent_core.v2", feasibility_verdict=bp.feasibility_verdict, question_kind=bp.question_kind,
        scientific_domain=bp.scientific_domain, problem_summary=bp.problem_summary, independent_var=bp.independent_var,
        horizon_low=bp.horizon_low, horizon_high=bp.horizon_high, archetype_hint="",
        quantities=[dict(name=s.name, description=s.description, unit=s.unit, role=_ROLE_BACK[s.role],
                         value_expr=s.value_expr, domain_low=s.domain_low, domain_high=s.domain_high,
                         sign=s.positivity, distribution="", origin=s.provenance) for s in bp.symbols],
        equations=[dict(name=e.id, form=e.form, lhs=e.lhs, rhs=e.rhs, solve_for=e.solve_for, guard=e.regime_condition,
                        origin=e.provenance) for e in bp.equations],
        functionals=[dict(name=f.id, op=f.op if f.op != "peak_abs" else "abs_max", target=f.target,
                          window_low=f.window_low, window_high=f.window_high, box=[], level="") for f in bp.functionals],
        claims=[dict(name=c.id, role=c.role, lhs=c.predicate_expr, op="", rhs="", quantifier=c.quantifier,
                     time_scope=c.time_scope, claim_unit=c.unit, config_key=c.config_key, source_quote=c.source_quote)
                for c in bp.intent_items],
        families=[f.model_dump() for f in bp.families], conservation_pools=[p.model_dump() for p in bp.conservation_pools],
        analyses=[a.model_dump() for a in bp.analyses], clarification_needed=list(bp.clarification_needed))


@pytest.mark.parametrize("name", sorted(ALL))
def test_golden_blueprints_roundtrip_through_core_with_identical_claim_lock(name: str) -> None:
    mode, prompt, payload = ALL[name]
    original = blueprint_from_wire(payload, mode=mode)
    core = intent_core_from_wire(core_from_blueprint(original))
    result = assemble_blueprint(core, user_prompt=prompt)

    assert compute_claim_lock(result.blueprint) == compute_claim_lock(original)
    assert assembled_claim_records(result.blueprint) == assembled_claim_records(original)
    r_orig = compile_blueprint(original, mode=mode, user_prompt=prompt)
    r_asm = compile_blueprint(result.blueprint, mode=mode, user_prompt=prompt)
    assert r_orig.ok, r_orig.diagnostics
    assert r_asm.ok, [(d.error_code, d.offending_id, d.math_explanation) for d in r_asm.diagnostics]
    assert r_asm.claim_lock == r_orig.claim_lock


@pytest.mark.parametrize("name", sorted(ALL))
def test_assembly_is_deterministic(name: str) -> None:
    mode, prompt, payload = ALL[name]
    core = intent_core_from_wire(core_from_blueprint(blueprint_from_wire(payload, mode=mode)))
    a = assemble_blueprint(core, user_prompt=prompt).blueprint
    b = assemble_blueprint(copy.deepcopy(core), user_prompt=prompt).blueprint
    assert a.model_dump_json() == b.model_dump_json()


def test_ledger_is_derived_never_written_by_the_model() -> None:
    mode, prompt, payload = ALL["trace4"]
    core = intent_core_from_wire(core_from_blueprint(blueprint_from_wire(payload, mode=mode)))
    bp = assemble_blueprint(core, user_prompt=prompt).blueprint
    refs = {a.symbol_or_eq_ref for a in bp.assumptions_ledger}
    for s in bp.symbols:
        if s.provenance in ("literature_standard", "assumed_default"):
            assert s.name in refs
    for e in bp.equations:
        if e.provenance in ("literature_standard", "assumed_default"):
            assert e.id in refs
    # the core wire schema carries no ledger / ids / links at all
    props = to_portable_wire_schema(IntentCore)["properties"]
    assert "assumptions_ledger" not in props and "reference_closure" not in props


def _tiny_core(**over) -> dict:
    base = dict(
        schema_version="invar.intent_core.v2", feasibility_verdict="OPTIMAL_DIRECT", question_kind="UNIVERSAL",
        scientific_domain="PHYSICS_THERMO", problem_summary="decay", independent_var="t", horizon_low="0",
        horizon_high="5", archetype_hint="ODE_PDE",
        quantities=[
            dict(name="t", description="time", unit="s", role="independent_var", value_expr="0", domain_low="",
                 domain_high="", sign="unspecified", distribution="", origin="user_explicit"),
            dict(name="q", description="conc", unit="mM", role="state", value_expr="3.0", domain_low="", domain_high="",
                 sign="nonnegative", distribution="", origin="user_explicit"),
            dict(name="k_rate", description="rate", unit="1/s", role="parameter", value_expr="0.1", domain_low="",
                 domain_high="", sign="positive", distribution="", origin="user_explicit")],
        equations=[dict(name="decay", form="ode", lhs="d(q)/dt", rhs="-K_rate * q", solve_for="", guard="",
                        origin="user_explicit")],
        functionals=[dict(name="q_min", op="min", target="q", window_low="", window_high="", box=[], level="")],
        claims=[dict(name="claim_1", role="HYPOTHESIS_CLAIM", lhs="q_min", op=">=", rhs="1.0",
                     quantifier="forall_domain", time_scope="always", claim_unit="mM", config_key="none",
                     source_quote="q stays at least 1.0 mM")],
        families=[], conservation_pools=[], analyses=[], clarification_needed=[])
    base.update(over)
    return base


_TINY_PROMPT = "q(0) = 3.0 mM decays with k_rate = 0.1 1/s over t in [0, 5] s. Claim: q stays at least 1.0 mM."


def test_unique_alias_is_rewritten_inside_equations_and_reported() -> None:
    res = assemble_blueprint(intent_core_from_wire(_tiny_core()), user_prompt=_TINY_PROMPT)
    assert res.blueprint.equations[0].rhs == "-k_rate * q"
    assert ("eq_decay", "K_rate", "k_rate") in res.alias_rewrites
    out = compile_blueprint(res.blueprint, mode="research", user_prompt=_TINY_PROMPT)
    assert out.ok, [(d.error_code, d.math_explanation) for d in out.diagnostics]


def test_ambiguous_or_unknown_names_are_never_invented_or_guessed() -> None:
    core = _tiny_core()
    core["quantities"].append(dict(name="kRate", description="dup alias", unit="1/s", role="parameter", value_expr="0.2",
                                   domain_low="", domain_high="", sign="unspecified", distribution="", origin="assumed_default"))
    core["equations"][0]["rhs"] = "-K_rate * q + mystery * q"
    res = assemble_blueprint(intent_core_from_wire(core), user_prompt=_TINY_PROMPT)
    # K_rate is ambiguous (k_rate / kRate), mystery is unknown: both stay untouched, neither becomes a symbol
    assert "K_rate" in res.blueprint.equations[0].rhs and "mystery" in res.blueprint.equations[0].rhs
    assert {n for _, n in res.unresolved_symbols} >= {"K_rate", "mystery"}
    assert "mystery" not in {s.name for s in res.blueprint.symbols}


def test_claims_are_never_rewritten_and_claim_lock_ignores_added_structure() -> None:
    core = _tiny_core()
    core["claims"][0]["rhs"] = "1.0"
    base = assemble_blueprint(intent_core_from_wire(core), user_prompt=_TINY_PROMPT).blueprint
    # add an unrelated assumed-default quantity + equation: ledger/ids grow, the Claim Lock must not move
    more = copy.deepcopy(core)
    more["quantities"].append(dict(name="z_aux", description="aux", unit="1", role="derived", value_expr="",
                                   domain_low="", domain_high="", sign="unspecified", distribution="", origin="assumed_default"))
    more["equations"].append(dict(name="aux_eq", form="algebraic_explicit", lhs="z_aux", rhs="2 * 1", solve_for="",
                                  guard="", origin="assumed_default"))
    grown = assemble_blueprint(intent_core_from_wire(more), user_prompt=_TINY_PROMPT).blueprint
    assert len(grown.assumptions_ledger) > len(base.assumptions_ledger)
    assert compute_claim_lock(grown) == compute_claim_lock(base)
    # a misspelled symbol inside a CLAIM is reported, never silently corrected
    bad = copy.deepcopy(core)
    bad["claims"][0]["lhs"] = "Q_MIN"
    res = assemble_blueprint(intent_core_from_wire(bad), user_prompt=_TINY_PROMPT)
    assert res.blueprint.intent_items[0].predicate_expr == "Q_MIN >= 1.0"
    assert ("claim:claim_1", "Q_MIN") in res.unresolved_symbols


def test_no_domain_is_invented_for_one_sided_sweep_parameter() -> None:
    core = _tiny_core()
    core["quantities"].append(dict(name="R_L", description="load", unit="ohm", role="sweep_param", value_expr="",
                                   domain_low="0", domain_high="", sign="positive", distribution="", origin="user_explicit"))
    bp = assemble_blueprint(intent_core_from_wire(core), user_prompt=_TINY_PROMPT).blueprint
    sym = next(s for s in bp.symbols if s.name == "R_L")
    assert (sym.domain_low, sym.domain_high) == ("0", "")
    out = compile_blueprint(bp, mode="research", user_prompt=_TINY_PROMPT)
    assert not out.ok and "E_DOMAIN_UNBOUND" in {d.error_code for d in out.diagnostics}


def test_positivity_is_dimension_derived_and_conservative() -> None:
    core = _tiny_core()
    base_q = dict(description="x", value_expr="1", domain_low="", domain_high="", sign="unspecified", distribution="",
                  origin="user_explicit")
    core["quantities"] += [
        dict(name="m_body", unit="kg", role="parameter", **base_q),
        dict(name="T_abs", unit="K", role="parameter", **base_q),
        dict(name="dT_rise", unit="K", role="parameter", **{**base_q, "description": "temperature rise"}),
        dict(name="theta", unit="degC", role="parameter", **base_q),
        dict(name="c_emp", unit="unknown", role="parameter", **base_q)]
    bp = assemble_blueprint(intent_core_from_wire(core), user_prompt=_TINY_PROMPT).blueprint
    pos = {s.name: s.positivity for s in bp.symbols}
    assert pos["m_body"] == "nonnegative" and pos["T_abs"] == "nonnegative"
    assert pos["dT_rise"] == "unspecified" and pos["theta"] == "unspecified" and pos["c_emp"] == "unspecified"
    assert "positive" not in {pos[n] for n in ("m_body", "T_abs", "dT_rise")}


def test_random_var_lowers_to_seeded_sampler_equation_and_unsupported_family_fails_loudly() -> None:
    core = _tiny_core()
    core["quantities"].append(dict(name="X", description="noise", unit="1", role="random_var", value_expr="",
                                   domain_low="", domain_high="", sign="unspecified", distribution="Normal(0, 1)",
                                   origin="user_explicit"))
    bp = assemble_blueprint(intent_core_from_wire(core), user_prompt=_TINY_PROMPT).blueprint
    eq = next(e for e in bp.equations if e.lhs == "X")
    assert eq.form == "monte_carlo_estimand" and "rand_normal01()" in eq.rhs
    core["quantities"][-1]["distribution"] = "Cauchy(0, 1)"
    with pytest.raises(AssemblyError):
        assemble_blueprint(intent_core_from_wire(core), user_prompt=_TINY_PROMPT)
    assert distribution_to_sampler("Uniform(a, b)") == "(a) + ((b) - (a)) * rand_uniform01()"


def test_functional_op_not_carried_by_the_wire_is_a_typed_error() -> None:
    core = _tiny_core()
    core["functionals"][0]["op"] = "argmax"
    with pytest.raises(AssemblyError):
        assemble_blueprint(intent_core_from_wire(core), user_prompt=_TINY_PROMPT)


def test_core_payload_detection_and_portable_wire_schema() -> None:
    assert is_intent_core_payload(_tiny_core()) and not is_intent_core_payload(ALL["trace1"][2])
    schema = to_portable_wire_schema(IntentCore)  # raises on unions / open objects / $ref
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(schema["properties"])
