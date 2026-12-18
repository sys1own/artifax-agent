"""Offline regression and anti-gaming tests (0 LLM calls) for four engine gaps seen in a four-prompt edge-case session.

1. ``phi_active``: two swept inputs acting through one scalar intermediate (parallel resistors) are not "dead".
2. ``FIXED_POINT_STABILITY``: two disjoint Krawczyk-certified equilibria refute a request for a unique one.
3. Formal division: ``tan(u) = sin(u) / cos(u)`` over a pole-free interval has a domain-proven nonzero denominator.
4. Vault novelty: no target x proof-mode pair is ever left ``UNCLASSIFIED``, and renamed duplicates are still rejected.
"""
from __future__ import annotations

import json
import re

import pytest

from hypo_verify.research import meaningfulness as m
from hypo_verify.research import uniqueness as u
from tests import edge4_cases as c
from tests.test_edge_case_fixes import _outcome, _run


def _certificate(result):
    return result.meaningfulness_certificate


# ---------------------------------------------------------------------------------------------------------------------
# Fix 1: phi_active over a rank-1 Jacobian
# ---------------------------------------------------------------------------------------------------------------------

def test_parallel_resistors_certify_although_both_inputs_act_through_one_scalar(tmp_path):
    result = _run(c.PARALLEL_PROMPT, c.parallel_form(), tmp_path)
    certificate, gates = _outcome(result)
    assert all(gates.values()), gates
    assert certificate["epistemic_verdict"] == "VERIFIED_DISCOVERY"
    assert certificate["positive_certificate"]["mode"] == "DUAL_MODE1_UNIVERSAL_UNSAT"
    audit = certificate["identifiability_audit"]
    # the joint Jacobian is rank one (everything flows through R_p), yet neither column is dead
    assert audit["coupling_passed"] and audit["dead_parameters"] == []
    assert audit["singular_values"][1] == pytest.approx(0.0, abs=1e-9)
    assert min(audit["column_norms"].values()) > 0.5


@pytest.mark.parametrize("p_load", [
    "V_s**2 / (4.0 * R_s) + 0.0 * R_b",                       # R_b is multiplied by zero (and R_a is unused)
    "V_s**2 * R_a / (R_s + R_a)**2 + 0.0 * R_b",              # R_a acts, R_b is a frozen no-op
    "V_s**2 * R_a / (R_s + R_a)**2 + R_b - R_b",              # R_b cancels
])
def test_a_dead_swept_input_still_fails_phi_active(tmp_path, p_load):
    form = c.parallel_form(formulas=[dict(name="P_load", unit="W", expr=p_load, origin="user_explicit")])
    result = _run(c.PARALLEL_PROMPT, form, tmp_path)
    assert result.epistemic_verdict != "VERIFIED_DISCOVERY", p_load
    certificate = _certificate(result)
    if hasattr(certificate, "identifiability_audit"):
        _, gates = _outcome(result)
        assert not gates["phi_active"], gates
        assert set(certificate.identifiability_audit.dead_parameters) & {"R_a", "R_b"}



# ---------------------------------------------------------------------------------------------------------------------
# Fix 2: certified multi-root non-uniqueness
# ---------------------------------------------------------------------------------------------------------------------

def test_a_bistable_toggle_switch_is_refuted_by_two_disjoint_certified_roots(tmp_path):
    result = _run(c.TOGGLE_PROMPT, c.toggle_form(), tmp_path)
    certificate, gates = _outcome(result)
    assert all(gates.values()), gates
    assert certificate["epistemic_verdict"] == "VERIFIED_FALSIFICATION"
    proof = certificate["falsification_certificate"]
    assert proof["mode"] == "FIXED_POINT_MULTIPLE_ROOTS"
    boxes = [root["box"] for root in proof["equilibria"]]
    assert len(boxes) >= 2 and all(r["certified_unique_root"] and r["inside_domain"] for r in proof["equilibria"])
    centres = sorted((sum(b["x1"]) / 2, sum(b["x2"]) / 2) for b in boxes)
    # the two stable equilibria of the toggle, (0.268, 3.732) and (3.732, 0.268)
    assert any(abs(x1 - 0.2679) < 1e-3 and abs(x2 - 3.7321) < 1e-3 for x1, x2 in centres), centres
    assert any(abs(x1 - 3.7321) < 1e-3 and abs(x2 - 0.2679) < 1e-3 for x1, x2 in centres), centres
    for i, a in enumerate(boxes):
        for b in boxes[i + 1:]:
            assert any(a[s][1] < b[s][0] or b[s][1] < a[s][0] for s in a)
    for box in boxes:
        assert 0.1 <= box["x1"][0] and box["x1"][1] <= 4.0 and 0.2 <= box["x2"][0] and box["x2"][1] <= 4.2
    assert "FIXED_POINT_MULTIPLE_ROOTS" in result.report and "not unique" in result.report


def test_a_box_around_one_toggle_root_is_still_verified_unique(tmp_path):
    # x1 in [0.1, 1.0], x2 in [3.0, 4.2] holds only (0.268, 3.732): uniqueness is proven, not refuted
    form = c.toggle_form(x1=("0.1", "1.0"), x2=("3.0", "4.2"), quote=c.TOGGLE_QUOTE.replace("[0.1, 4.0]", "[0.1, 1.0]").replace("[0.2, 4.2]", "[3.0, 4.2]"))
    prompt = c.TOGGLE_PROMPT.replace(c.TOGGLE_QUOTE, form["source_quote"])
    certificate, gates = _outcome(_run(prompt, form, tmp_path))
    assert all(gates.values()), gates
    assert certificate["epistemic_verdict"] == "VERIFIED_DISCOVERY"
    assert certificate["positive_certificate"]["mode"] == "FIXED_POINT_KRAWCZYK_HURWITZ"


@pytest.mark.serial
def test_one_root_with_an_unresolved_remainder_stays_fail_closed():
    # x = 1 is a simple stable root; x = 2 is a double root no Krawczyk box can certify, so the enumeration never closes
    from tests.test_unique_equilibrium import _run as run_unique
    result = run_unique("a unique stable equilibrium", "-(x - a) * (x - 2)**2")
    assert result.epistemic_verdict == "INCONCLUSIVE_UNVERIFIED"
    assert result.meaningfulness_certificate.positive_certificate.failure_reason == "UNIQUE_EQUILIBRIUM_NOT_PROVEN"


def _multiple_roots_certificate(boxes, **update):
    fields = dict(
        mode="FIXED_POINT_MULTIPLE_ROOTS", ihcg_digest="0" * 64, epsilon_total=0.0, fidelity_passed=True, reliability_passed=True,
        boxes_evaluated=10, effective_max_boxes=100, enclosure_method="INTERVAL_ROOT_ENUMERATION",
        epistemic_verdict=m.EpistemicVerdict.VERIFIED_FALSIFICATION,
        equilibria=tuple({"box": b, "certified_unique_root": True, "inside_domain": True, "stability": "STABLE"} for b in boxes))
    fields.update(update)
    return m.FalsificationCertificate(**fields)


def test_multiple_roots_certificate_accepts_only_disjoint_certified_boxes():
    a, b = {"x": [0.0, 1.0]}, {"x": [2.0, 3.0]}
    assert _multiple_roots_certificate([a, b]).passed
    with pytest.raises(ValueError):  # VERIFIED_FALSIFICATION demands closed evidence
        _multiple_roots_certificate([a, {"x": [0.5, 1.5]}])  # overlapping boxes may be one root
    with pytest.raises(ValueError):
        _multiple_roots_certificate([a])  # a single root refutes nothing
    with pytest.raises(ValueError):
        _multiple_roots_certificate([a, {"x": [1.0, 2.0]}])  # touching at x = 1: not strictly separated
    open_ = _multiple_roots_certificate([a, b], epistemic_verdict=m.EpistemicVerdict.INCONCLUSIVE_UNVERIFIED)
    assert not open_.passed
    uncertified = _multiple_roots_certificate([a, b]).model_copy(update={"equilibria": (
        {"box": a, "certified_unique_root": True, "inside_domain": True}, {"box": b, "certified_unique_root": False, "inside_domain": True})})
    assert not uncertified.passed
    outside = _multiple_roots_certificate([a, b]).model_copy(update={"equilibria": (
        {"box": a, "certified_unique_root": True, "inside_domain": True}, {"box": b, "certified_unique_root": True, "inside_domain": False})})
    assert not outside.passed


# ---------------------------------------------------------------------------------------------------------------------
# Fix 3: formal division over tan(u) = sin(u) / cos(u)
# ---------------------------------------------------------------------------------------------------------------------

def test_waveguide_boundary_is_certified_with_micro_scale_constants(tmp_path):
    result = _run(c.WAVEGUIDE_PROMPT, c.waveguide_form(), tmp_path)
    certificate, gates = _outcome(result)
    assert all(gates.values()), gates
    assert certificate["epistemic_verdict"] == "VERIFIED_BOUNDARY_DISCOVERY"
    boundary = certificate["boundary_certificate"]
    ends = sorted(boundary[side]["u"] for side in ("valid_witness_theta", "falsified_witness_theta"))
    assert 0.6290 < ends[0] <= ends[1] < 0.6296 and ends[1] - ends[0] < 1e-2


def _canonical_over(expression: str, low: float, high: float):
    tags = {"u": dict(role="CONTROL_PARAM", si_dim=[0] * 7, semantic_tag=0, unit_scale=[1, 1],
                      positive=low > 0, domain=[low, high])}
    return u._native_canonical(u._tagged([expression], tags))


@pytest.mark.parametrize("low, high", [(0.20, 0.75), (1e-3, 1.5), (-1.4, 1.4)])
def test_a_pole_free_tan_has_a_proven_nonzero_denominator(low, high):
    assert _canonical_over("u * (sin(u) / cos(u)) - 0.5", low, high)


@pytest.mark.parametrize("expression, low, high", [
    ("u * (sin(u) / cos(u)) - 0.5", 0.20, 2.0),     # the pole at pi/2 lies inside
    ("u * (sin(u) / cos(u)) - 0.5", 1.5, 1.6),      # a narrow interval around it
    ("u * (sin(u) / cos(u)) - 0.5", -0.5, 4.0),     # wider than pi
    ("1 / u - 2", -1.0, 1.0),                       # a plain denominator that vanishes
])
def test_a_denominator_that_can_vanish_still_fails_closed(expression, low, high):
    with pytest.raises(u.CanonicalizationError, match="nonzero denominator"):
        _canonical_over(expression, low, high)


def test_waveguide_over_a_pole_straddling_phase_range_is_never_certified(tmp_path):
    form = c.waveguide_form(low="0.20", high="2.0")
    prompt = c.WAVEGUIDE_PROMPT.replace("[0.20, 0.75]", "[0.20, 2.0]")
    result = _run(prompt, form, tmp_path)
    assert result.epistemic_verdict not in {"VERIFIED_DISCOVERY", "VERIFIED_BOUNDARY_DISCOVERY"}


# ---------------------------------------------------------------------------------------------------------------------
# Fix 4: Vault novelty classification, every target and proof mode
# ---------------------------------------------------------------------------------------------------------------------

def test_the_sigmoid_actuator_sweep_is_falsified_with_all_eight_gates(tmp_path):
    certificate, gates = _outcome(_run(c.ACTUATOR_PROMPT, c.actuator_form(), tmp_path))
    assert all(gates.values()), gates
    assert certificate["epistemic_verdict"] == "VERIFIED_FALSIFICATION"
    assert certificate["falsification_certificate"]["mode"] == "MODE2A_COUNTEREXAMPLE"
    assert certificate["uniqueness_audit"]["vault_class"] == "NOVEL_FIRST_IN_VAULT"


def _is_classified(certificate: dict) -> bool:
    audit = certificate["uniqueness_audit"]
    return audit["vault_class"] is not None and "UNCLASSIFIED" not in json.dumps(certificate.get("failure_reason"))


def test_claims_that_collapse_onto_the_repeating_set_do_not_collide_across_models(tmp_path):
    """Seen live: after one VERIFIED entry, every later run whose claim normalised to `1 >= 0` failed phi_novel unclassified."""
    first, second = (_outcome(_run(prompt, form, tmp_path)) for prompt, form in (
        (c.PARALLEL_PROMPT, c.parallel_form()), (c.ACTUATOR_PROMPT, c.actuator_form())))
    for certificate, gates in (first, second):
        assert all(gates.values()), gates
        assert _is_classified(certificate)
    assert first[0]["epistemic_verdict"] == "VERIFIED_DISCOVERY" and second[0]["epistemic_verdict"] == "VERIFIED_FALSIFICATION"
    assert second[0]["uniqueness_audit"]["vault_class"] == "NOVEL_INDEPENDENT"


def _rename(text, mapping):
    for old, new in mapping.items():
        text = re.sub(rf"(?<![A-Za-z0-9]){re.escape(old)}(?![A-Za-z0-9])", new, text)
    return text


def _renamed(prompt, form, mapping):
    return _rename(prompt, mapping), json.loads(_rename(json.dumps(form), mapping))


@pytest.mark.parametrize("name, prompt, form, mapping", [
    ("sweep", c.PARALLEL_PROMPT, c.parallel_form(), {"R_a": "S_a", "R_b": "S_b"}),
    ("boundary", c.WAVEGUIDE_PROMPT, c.waveguide_form(), {"u": "w", "lambda0": "lam", "n1": "nA", "n2": "nB"}),
    ("stability", c.TOGGLE_PROMPT, c.toggle_form(), {"x1": "y1", "x2": "y2", "x_1": "y_1", "x_2": "y_2"}),
])
def test_renamed_duplicates_are_still_rejected_by_phi_novel(tmp_path, name, prompt, form, mapping):
    first_certificate, first_gates = _outcome(_run(prompt, form, tmp_path))
    assert all(first_gates.values()), (name, first_gates)
    renamed_prompt, renamed_form = _renamed(prompt, form, mapping)
    second = _run(renamed_prompt, renamed_form, tmp_path)
    certificate, gates = _outcome(second)
    assert certificate["uniqueness_audit"]["vault_class"] == "EXACT_ALGEBRAIC_DUPLICATE", (name, certificate["uniqueness_audit"])
    assert not gates["phi_novel"] and certificate["epistemic_verdict"] == "INCONCLUSIVE_UNVERIFIED"


def test_unresolved_prior_relations_are_named_not_unclassified():
    unclassified = u.VaultUniquenessAudit(passed=False, vault_class="UNRESOLVED_PRIOR_RELATION", failure_reason="NOVELTY_UNPROVEN")
    assert unclassified.vault_class in u.VaultClass.__args__
    audit = m.UniquenessAudit(passed=False, cds_model_hash="0" * 64, cds_claim_hash="1" * 64, cds_full_hash="2" * 64,
                              vault_class="UNCOUPLED_MODEL_SUBSTITUTION", reference_nontrivial=True)
    assert audit.vault_class == "UNCOUPLED_MODEL_SUBSTITUTION"
    informative = u.CdsTriplet.model_construct(canonical_claim_expressions=("((((1)*((pi0)**(1)))+(-3)) > 0)",))
    constant = u.CdsTriplet.model_construct(canonical_claim_expressions=("((((1)*(1))) >= 0)",))
    assert u._claim_is_informative(informative) and not u._claim_is_informative(constant)
