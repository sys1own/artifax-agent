"""Line 2 fidelity & Claim Lock tests (Sections 7.2–7.3, 9.2)."""
from __future__ import annotations

import copy

from hypo_verify.nl.contracts import blueprint_from_wire
from hypo_verify.nl.fidelity import check_fidelity, compute_claim_lock
from tests.fixtures.nl.golden_blueprints import TRACE1, TRACE1_PROMPT, TRACE2, TRACE2_PROMPT, claim


def test_casual_prose_and_trace2_pass_fidelity() -> None:
    f1 = check_fidelity(blueprint_from_wire(TRACE1, mode="research"), user_prompt=TRACE1_PROMPT, mode="research")
    assert f1.ok

    f2 = check_fidelity(blueprint_from_wire(TRACE2, mode="research"), user_prompt=TRACE2_PROMPT, mode="research")
    assert f2.ok
    assert len(f2.claim_lock) == 64


def test_invented_claim_never_certifiable() -> None:
    inv = copy.deepcopy(TRACE1)
    inv["intent_items"].append(
        claim("c_fake", "HYPOTHESIS_CLAIM", "net_drive_half < 0", TRACE1_PROMPT, "point_eval")
    )
    res = check_fidelity(blueprint_from_wire(inv, mode="research"), user_prompt=TRACE1_PROMPT, mode="research")
    assert res.ok  # demoted to REQUESTED_QUANTITY since no testable clause exists in casual prompt
    demoted = next(c for c in res.blueprint.intent_items if c.id == "c_fake")
    assert demoted.role == "REQUESTED_QUANTITY"
    assert any("not a user claim" in adv for adv in res.advisories)


def test_ungrounded_claim_with_testable_clause_emits_error() -> None:
    bad = copy.deepcopy(TRACE2)
    bad["intent_items"][0]["source_quote"] = "Claim: A(t) remains"  # omits threshold 4.0
    res = check_fidelity(blueprint_from_wire(bad, mode="research"), user_prompt=TRACE2_PROMPT, mode="research")
    assert not res.ok
    assert any(d.error_code == "E_UNGROUNDED_CLAIM" for d in res.diagnostics)


def test_flipped_comparator_emits_predicate_drift() -> None:
    flipped = copy.deepcopy(TRACE2)
    flipped["intent_items"][0]["predicate_expr"] = "A_min <= 4.0"  # prompt says >= 4.0
    res = check_fidelity(blueprint_from_wire(flipped, mode="research"), user_prompt=TRACE2_PROMPT, mode="research")
    assert not res.ok
    assert any(d.error_code == "E_PREDICATE_DRIFT" for d in res.diagnostics)


def test_numeric_literal_lost_and_dropped_regime_branch() -> None:
    dropped = copy.deepcopy(TRACE2)
    dropped["equations"] = [e for e in dropped["equations"] if e["id"] != "eq_u2"]
    res = check_fidelity(blueprint_from_wire(dropped, mode="research"), user_prompt=TRACE2_PROMPT, mode="research")
    assert not res.ok
    codes = {d.error_code for d in res.diagnostics}
    assert "E_NUMERIC_LITERAL_LOST" in codes
    assert "E_DROPPED_REGIME_BRANCH" in codes


def test_gamed_claim_demotion_detected() -> None:
    gamed = copy.deepcopy(TRACE2)
    gamed["intent_items"] = [it for it in gamed["intent_items"] if it["id"] != "claim_1"]
    res = check_fidelity(blueprint_from_wire(gamed, mode="research"), user_prompt=TRACE2_PROMPT, mode="research")
    assert not res.ok
    assert any(d.error_code == "E_GAMED_CLAIM_DEMOTION" for d in res.diagnostics)


def test_claim_lock_changes_if_symbol_unit_changes() -> None:
    bp1 = blueprint_from_wire(TRACE2, mode="research")
    bp2_d = copy.deepcopy(TRACE2)
    for s in bp2_d["symbols"]:
        if s["name"] == "A":
            s["unit"] = "mol/L"
    bp2 = blueprint_from_wire(bp2_d, mode="research")
    assert compute_claim_lock(bp1) != compute_claim_lock(bp2)


# -- LaTeX-typeset prompts (live regression: resonant wireless-power-transfer hypothesis) ---------------------------

_LATEX_PROMPT = (
    r"Take positive resistive load $R_L > 0\ \Omega$. The maximum achievable load power over $R_L > 0$ is $P_{L,\max}$. "
    r"Does there exist any pair that simultaneously achieves $\eta \ge 0.80$ and $P_L \ge 0.80\,P_{L,\max}$?"
)


def test_latex_relation_commands_are_quantitative_clauses():
    from hypo_verify.ir.provenance import scan_quantitative_clauses

    numbers = [(c.comparator, c.number_text) for c in scan_quantitative_clauses(_LATEX_PROMPT)]
    assert (r"\ge", "0.80") in numbers and numbers.count((r"\ge", "0.80")) == 2, numbers


def test_latex_comparators_normalize_and_do_not_swallow_other_commands():
    from hypo_verify.ir.provenance import normalize_latex_comparators

    assert normalize_latex_comparators(r"a \ge 1, b \leq 2, c \neq 3, d \gt 4") == "a ≥ 1, b ≤ 2, c ≠ 3, d > 4"
    assert normalize_latex_comparators(r"\left( \neg x \right) \gets y") == r"\left( \neg x \right) \gets y"


def test_over_a_math_relation_does_not_double_count_the_same_number():
    from hypo_verify.ir.provenance import scan_quantitative_clauses

    clauses = scan_quantitative_clauses(r"maximum load power over $R_L > 0$ is finite")
    assert [c.comparator for c in clauses] == [">"], clauses
    # a genuine "over <number>" threshold is still a clause
    assert [c.comparator for c in scan_quantitative_clauses("temperature stays over 350 K")] == ["over"]


def test_latex_ge_claim_quote_binds_as_hypothesis_target():
    from hypo_verify.ir.provenance import bind_obligation_provenance

    quote = r"$\eta \ge 0.80$"
    bound = bind_obligation_provenance(
        _LATEX_PROMPT,
        {"id": "c1", "expression": "eta >= 0.80",
         "provenance": {"origin": "USER_PROMPT", "quote": quote, "thresholds": ["0.80"]}},
        question_kind="HYPOTHESIS",
    )
    assert bound["obligation_class"] == "HYPOTHESIS_TARGET" and bound["prompt_span"]


def test_latex_ge_quote_cannot_flip_polarity():
    from hypo_verify.nl.fidelity import _check_comparator_polarity

    class _Item:
        predicate_expr = "eta <= 0.80"
        source_quote = r"$\eta \ge 0.80$"

    assert _check_comparator_polarity(_Item()) is False
    _Item.predicate_expr = "eta >= 0.80"
    assert _check_comparator_polarity(_Item()) is True


def test_positivity_declaration_covers_a_restated_sign_constraint():
    from hypo_verify.nl.fidelity import _sign_constraint_spans

    bp = blueprint_from_wire(TRACE1, mode="research")
    target = bp.symbols[0]
    prompt = f"Take positive load ${target.name} > 0$ and also {target.name} >= 0 here, plus Z_unknown > 0."
    declared = bp.model_copy(update={"symbols": [target.model_copy(update={"positivity": "positive"}), *bp.symbols[1:]]})
    nonneg = bp.model_copy(update={"symbols": [target.model_copy(update={"positivity": "nonnegative"}), *bp.symbols[1:]]})
    plain = bp.model_copy(update={"symbols": [target.model_copy(update={"positivity": "unspecified"}), *bp.symbols[1:]]})
    assert len(_sign_constraint_spans(prompt, declared)) == 2   # '>' and '>=' both satisfied by "positive"
    assert len(_sign_constraint_spans(prompt, nonneg)) == 1     # strict '>' is NOT implied by "nonnegative"
    assert _sign_constraint_spans(prompt, plain) == []          # undeclared sign constraints stay checked


def test_product_scientific_notation_is_one_numeric_literal():
    """Live regression: `\\sigma = 5.670374419 \\times 10^{-8}` was reported lost although the blueprint carried 5.670374419e-8."""
    base = blueprint_from_wire(TRACE2, mode="research")

    def with_constant(value: str):
        extra = base.symbols[0].model_copy(update={"name": "sigma_sb", "value_expr": value, "domain_low": "", "domain_high": ""})
        return base.model_copy(update={"symbols": [*base.symbols, extra]})

    for tail in (r"\times 10^{-3}", r"× 10^-3", r"x 10^{-3}", r"\cdot 10^{-3}"):
        prompt = TRACE2_PROMPT + f" The constant sigma = 7.5 {tail} applies."
        lost = [d for d in check_fidelity(with_constant("7.5e-3"), user_prompt=prompt, mode="research").diagnostics
                if d.error_code == "E_NUMERIC_LITERAL_LOST" and "7.5" in d.offending_id]
        assert lost == [], (tail, lost)
    prompt = TRACE2_PROMPT + r" The constant sigma = 7.5 \times 10^{-3} applies."
    wrong = [d for d in check_fidelity(with_constant("7.5e-4"), user_prompt=prompt, mode="research").diagnostics
             if d.error_code == "E_NUMERIC_LITERAL_LOST" and "7.5" in d.offending_id]
    assert wrong, "a wrong exponent must still be reported as a lost literal"


def test_quantification_domain_noun_phrase_is_not_a_testable_clause() -> None:
    """'over the box x in [0, 2]' is a search domain, not a claim: it must not demand a bound HYPOTHESIS_CLAIM."""
    from hypo_verify.ir.provenance import scan_quantitative_clauses
    from hypo_verify.nl.fidelity import _CLAIM, _covered_spans, _span_overlaps_any

    prompt = ("Compute y, defined algebraically as y = x*z/(1+x), over the box x in [0, 2] and z in [1, 3]. "
              "Claim: y is greater than or equal to 5.")
    bp = blueprint_from_wire(TRACE2, mode="research")
    spans = _covered_spans(prompt, bp)
    testable = [c for c in scan_quantitative_clauses(prompt)
                if not _span_overlaps_any(c.start, c.end, spans) and _CLAIM.search(c.quote)]
    quotes = " | ".join(c.quote for c in testable)
    assert "over the box" not in quotes
    assert any("5" in c.number_text for c in testable)  # the real threshold clause is still testable
