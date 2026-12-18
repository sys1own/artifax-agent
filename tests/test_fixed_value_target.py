"""FIXED_VALUE_CLAIM_CHECK: the advisory target for a claim about a value fixed by its inputs. Zero LLM calls.

Found in the live sweep: a Gaussian-tail claim had no certified target, so the planner labelled it COMPUTE_ONLY ("nothing is asserted"),
that label reached the Stage 2 compiler, and the brief failed to compile (NL_UNGROUNDED_CLAIM). It now has its own advisory target.
"""
from __future__ import annotations

import json

from hypo_verify.ir.capabilities import (ADVISORY_TARGETS, get_manifest, infer_target_id, manifest_to_public_dict,
                                         render_manifest_for_prompt)
from hypo_verify.nl.assemble import assemble_blueprint
from hypo_verify.nl.core_schema import IntentCore
from hypo_verify.nl.lower_sciir import lower_to_sciir
from hypo_verify.nl.structure import analyze_structure
from hypo_verify.research.nl_plan import _advisory_notes, _target_id_for_compiled
from tests.audit.authored import claim, core, eq, q

FIXED = "FIXED_VALUE_CLAIM_CHECK"
MC = "MONTE_CARLO_PROBABILITY_CONTRAST"


def test_it_is_an_advisory_target_never_a_certified_one():
    m = get_manifest()
    assert FIXED in m.advisory_ids and FIXED not in m.target_ids and FIXED in m.known_target_ids
    spec = m.advisory_target(FIXED)
    assert spec.archetype == "ALGEBRAIC_CLOSURE" and spec.verdict == "INCONCLUSIVE_UNVERIFIED" and spec.allowed_functional_ops == ()
    public = manifest_to_public_dict()
    entry = next(a for a in public["advisory_targets"] if a["target_id"] == FIXED)
    assert entry["certified_verdict_possible"] is False and FIXED not in public["available_target_ids"]
    assert [a.target_id for a in ADVISORY_TARGETS][:2] == [MC, FIXED]  # the Monte Carlo target keeps its position


def test_routing_by_compiled_structure():
    assert infer_target_id(archetype="ALGEBRAIC_CLOSURE", has_claim=True) == FIXED
    assert infer_target_id(archetype="ALGEBRAIC_CLOSURE", has_claim=False) == "COMPUTE_ONLY"  # a pure computation is unchanged
    assert infer_target_id(archetype="MONTE_CARLO", has_claim=True, has_statistical_claim=True) == MC
    assert infer_target_id(archetype="MONTE_CARLO", has_claim=True) is None
    assert infer_target_id(archetype="PARAM_SWEEP", has_claim=True, quantifiers=("exists_domain",)) == "PARAM_SWEEP_EXISTENCE"


def test_each_surface_says_the_right_thing_about_each_advisory_target():
    for mode in ("planner", "feasibility"):
        text = render_manifest_for_prompt(mode)
        assert FIXED in text and "an advisory interval check of the claim (HOLDS, REFUTED or UNDECIDED), not a verified verdict" in text
        assert "ACCEPTED, ADVISORY" in text and "a certified statistical interval, not a verified verdict" in text  # the MC wording is intact
        assert f"that is {FIXED}" in text  # a closed-form probability is sent here, not to the Monte Carlo target
    planner = render_manifest_for_prompt("planner")
    assert f"FOR {FIXED}: state the formula once, then the ONE claim" in planner
    assert f"FOR {FIXED}" not in render_manifest_for_prompt("feasibility")  # the brief-writing rules are for the planner only
    assert "Never mention trial or replicate counts" not in planner.split(f"FOR {FIXED}")[1]  # the wording does not leak across targets


def test_the_compiler_is_told_what_to_declare_for_each_target():
    fixed = render_manifest_for_prompt("compiler", FIXED)
    assert "declare the inputs as parameters" in fixed and "no random_var" in fixed and "Binomial(n, p) random_var" not in fixed
    mc = render_manifest_for_prompt("compiler", MC)
    assert "Binomial(n, p) random_var" in mc and "declare the inputs as parameters" not in mc


def test_the_plan_advisory_note_is_per_target():
    assert "HOLDS, REFUTED or UNDECIDED" in _advisory_notes(FIXED)[0] and "never a verified verdict" in _advisory_notes(FIXED)[0]
    assert "Clopper-Pearson" not in _advisory_notes(FIXED)[0]
    assert "Clopper-Pearson" in _advisory_notes(MC)[0]


def _compiled_target(op, threshold, with_claim=True):
    qs = [q("a", "1", "parameter", "2"), q("b", "1", "parameter", "3"), q("y", "1", "observable", "")]
    claims = [claim("y", op, threshold, f"Is y at least {threshold}?", "1", quantifier="point_eval", time_scope="none")] if with_claim else [
        claim("y", "", "", "Compute y", "1", quantifier="none", time_scope="none", role="REQUESTED_QUANTITY")]
    c = IntentCore.model_validate(core(scientific_domain="MATHEMATICS", problem_summary="fixed value", archetype_hint="", question_kind="POLAR" if with_claim else "COMPUTE",
                                       quantities=qs, equations=[eq("e", "algebraic_explicit", "y", "a * b")], functionals=[], claims=claims))
    pr = f"A gain a = 2 and b = 3 give y = a * b. Is y at least {threshold}?" if with_claim else "A gain a = 2 and b = 3 give y = a * b. Compute y"
    asm = assemble_blueprint(c, user_prompt=pr)
    sealed = lower_to_sciir(asm.blueprint, analyze_structure(asm.blueprint, mode="research"), user_prompt=pr)
    assert sealed.ok, [d.math_explanation for d in sealed.diagnostics]
    return _target_id_for_compiled(asm.blueprint, json.loads(sealed.sealed.ir.to_rust_json()))


def test_a_compiled_fixed_value_claim_matches_the_advisory_target_and_a_computation_does_not():
    assert _compiled_target(">=", "10") == FIXED
    assert _compiled_target(">=", "10", with_claim=False) == "COMPUTE_ONLY"
