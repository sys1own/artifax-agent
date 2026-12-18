"""Deterministic, semantics-preserving lifts found by the first live canary pass (each is an exact identity, never a guess)."""
from __future__ import annotations

from hypo_verify.nl.assemble import assemble_blueprint
from hypo_verify.nl.core_schema import IntentCore, intent_core_from_wire
from tests.audit.authored import claim, core, eq, fn, q
from tests.audit.authored_cores import RESPONSES, p1_core


def _asm(payload):
    return assemble_blueprint(intent_core_from_wire(payload))


def test_a_bare_quantity_that_repeats_a_functional_name_is_the_functional_itself():
    payload = p1_core()
    payload["quantities"].append(q("P_Lmax", "W", "observable"))  # the model declared the functional's output a second time
    asm = _asm(payload)
    assert [s.name for s in asm.blueprint.symbols].count("P_Lmax") == 1
    # ...but a quantity that is genuinely defined elsewhere still collides (fail closed)
    clash = p1_core()
    clash["quantities"].append(q("P_Lmax", "W", "observable"))
    clash["equations"].append(eq("def_pmax", "algebraic_explicit", "P_Lmax", "P_L"))
    try:
        intent_core_from_wire(clash)
    except ValueError as exc:
        assert "collides" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("a defined quantity must still collide with the functional name")


def test_max_of_abs_is_folded_to_the_peak_magnitude_functional():
    payload = dict(RESPONSES["A_damped_oscillator_claim"])
    payload["functionals"] = [fn("A_win", "max", "abs(x)", "3", "10")]
    asm = _asm(payload)
    folded = next(f for f in asm.blueprint.functionals if f.id == "A_win")
    assert folded.op == "peak_abs" and folded.target == "x" and "abs_target_folded:A_win" in asm.notes
    payload["functionals"] = [fn("A_win", "min", "abs(x)", "3", "10")]  # min |x| is NOT a peak magnitude: left alone
    assert next(f for f in _asm(payload).blueprint.functionals if f.id == "A_win").target == "abs(x)"


def test_a_split_existence_question_is_rejoined_into_one_conjunction():
    payload = p1_core()
    quote = payload["claims"][0]["source_quote"]
    payload["claims"] = [claim("eta", ">=", "0.60", quote, "1", quantifier="exists_domain"),
                         claim("P_L", ">=", "0.80 * P_Lmax", quote, "1", quantifier="exists_domain")]
    payload["claims"][1]["name"] = "claim_2"
    asm = _asm(payload)
    hyp = [i for i in asm.blueprint.intent_items if i.role == "HYPOTHESIS_CLAIM"]
    assert len(hyp) == 1 and "eta >= 0.60" in hyp[0].predicate_expr and "P_L >= 0.80 * P_Lmax" in hyp[0].predicate_expr
    # universal claims are never merged: each conjunct is independently quantified
    payload["claims"] = [dict(c, quantifier="forall_domain") for c in payload["claims"]]
    assert len([i for i in _asm(payload).blueprint.intent_items if i.role == "HYPOTHESIS_CLAIM"]) == 2


def test_a_window_written_on_the_horizon_does_not_move_the_initial_time():
    payload = dict(RESPONSES["A_damped_oscillator_claim"])
    payload["horizon_low"], payload["horizon_high"] = "3", "10"
    for quantity in payload["quantities"]:
        if quantity["role"] == "independent_var":
            quantity["domain_low"], quantity["domain_high"] = "3", "10"
    asm = _asm(payload)
    assert asm.blueprint.horizon_low == "0" and asm.blueprint.horizon_high == "10"
    assert any(n.startswith("horizon_low_reset_to_initial_time") for n in asm.notes)
    # without a windowed functional the stated horizon is respected
    payload["functionals"] = []
    assert _asm(payload).blueprint.horizon_low == "3"
