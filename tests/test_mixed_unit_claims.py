"""Offline tests (0 LLM calls): a conjunction bounding quantities of different units names no single claim unit.

`L_loss <= 1.03 * L_min and Z_0 >= 125 Ohm` is one claim (one witness must satisfy both clauses) but cannot carry one unit. A
model that names one of the clauses' units ("1") gets `E_CLAIM_UNIT_MISMATCH` on the other. When every conjunct bounds a
declared quantity, the quantities differ in unit and the named unit is one of theirs, the claim names none and each number is
read in its own quantity's unit. Every other shape is left for the unit check to judge.
"""
from __future__ import annotations

import pytest

from hypo_verify.nl.assemble import assemble_blueprint
from hypo_verify.nl.core_schema import IntentCore
from hypo_verify.nl.fidelity import check_fidelity
from hypo_verify.research import meaningfulness as m
from tests.test_homogeneous_minmax_and_extremum_log import COAX_PROMPT, _coax, _frontend, _pipeline


def _form(predicate: str, unit: str) -> dict:
    form = _coax(predicate)
    form["claims"][0]["claim_unit"] = unit
    return form


def _item(predicate: str, unit: str):
    blueprint = assemble_blueprint(IntentCore.model_validate(_form(predicate, unit)), user_prompt=COAX_PROMPT).blueprint
    return next(i for i in blueprint.intent_items if i.role == "HYPOTHESIS_CLAIM")


@pytest.mark.parametrize("predicate, unit", [
    ("L_loss <= 1.03 * L_min and Z_0 >= 125.0", "1"),
    ("(L_loss <= 1.03 * L_min) and (Z_0 >= 125.0)", "1"),
    ("Z_0 >= 125.0 and r >= 3.0", "1"),                       # two absolute thresholds in different units
])
def test_a_conjunction_whose_threshold_is_in_another_unit_names_none(predicate, unit):
    assert _item(predicate, unit).unit == ""


@pytest.mark.parametrize("predicate, unit", [
    ("L_loss <= 1.03 * L_min", "1"),                          # one unit throughout: kept
    ("Z_0 >= 125.0", "Ohm"),
    ("L_loss <= 1.03 * L_min and Z_0 >= 125.0", "Ohm"),       # the thresholds' own unit is already named: nothing to repair
    ("L_loss <= 1.03 * L_min and Z_0 >= 125.0", "Ω"),
    ("r >= 2.0 and L_loss <= 1.03 * L_min", "1"),             # absolute threshold already in the named unit (the P1 shape)
    ("L_loss <= 1.03 * L_min and Z_0 >= 125.0", "kg"),        # a unit that is none of the bounded quantities': left to the check
    ("L_loss <= 1.03 * L_min and Z_0 * 2 >= 250.0", "1"),     # a conjunct that bounds no declared quantity on its own
    ("Z_0 >= 125.0 or r >= 3.0", "1"),                         # not a conjunction
])
def test_every_other_shape_is_left_as_written(predicate, unit):
    assert _item(predicate, unit).unit == unit


def test_the_mismatch_is_still_reported_where_the_unit_names_neither_quantity():
    fe = _frontend(COAX_PROMPT, _form("L_loss <= 1.03 * L_min and Z_0 >= 125.0", "kg"))
    assert not fe.ok


@pytest.mark.parametrize("predicate", [
    "L_loss <= 1.03 * L_min",                      # a clause dropped
    "L_loss <= 1.03 * L_min and Z_0 >= 100.0",     # a threshold altered
    "L_loss <= 1.10 * L_min and Z_0 >= 125.0",
])
def test_the_claim_lock_still_trips_on_dropped_or_altered_clauses(predicate):
    blueprint = assemble_blueprint(IntentCore.model_validate(_form(predicate, "1")), user_prompt=COAX_PROMPT).blueprint
    result = check_fidelity(blueprint, user_prompt=COAX_PROMPT, mode="research")
    assert "E_GAMED_CLAIM_DEMOTION" in {d.error_code for d in result.diagnostics}


def test_the_unit_slip_no_longer_stops_the_coaxial_falsification(tmp_path):
    result = _pipeline(COAX_PROMPT, _form("L_loss <= 1.03 * L_min and Z_0 >= 125.0", "1"), tmp_path)
    gates = m.meaningfulness_gates(result.meaningfulness_certificate)
    assert all(gates.values()), gates
    assert str(result.epistemic_verdict) == "VERIFIED_FALSIFICATION"
