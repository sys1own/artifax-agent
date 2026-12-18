from hypo_verify.nl.planlint import lint_plan, render_findings


def codes(prompt, deriv=""):
    return {f.code for f in lint_plan(prompt, deriv)}


def test_unbound_sweep_domain_flagged_and_cleared_by_a_bracket():
    assert "UNBOUND_SWEEP_DOMAIN" in codes("Find the value of k that maximizes the yield of the reaction.")
    assert "UNBOUND_SWEEP_DOMAIN" not in codes("Find the value of k in [0.1, 5] that maximizes the yield.")
    assert "UNBOUND_SWEEP_DOMAIN" not in codes("Maximize yield for k between 0.1 and 5.")


def test_unsupported_functionals_are_reported_not_fabricated():
    assert "UNSUPPORTED_FUNCTIONAL" in codes("Report the settling time of the loop.")
    # erf is in the formal function set (P1-2): a Gaussian tail via the error function must NOT be reported as unsupported
    assert "UNSUPPORTED_FUNCTIONAL" not in codes("Compute P(X>2) using the error function.")
    assert codes("Simple decay of q at rate 0.1 1/s.") == set()


def test_dimensional_contradiction_on_one_symbol():
    assert "DIMENSIONAL_CONTRADICTION" in codes("Let L = 2 m. Later L = 3 s is used.")
    assert "DIMENSIONAL_CONTRADICTION" not in codes("Let L = 2 m and L = 300 cm.")


def test_render_is_empty_without_findings_and_labelled_otherwise():
    assert render_findings(()) == ""
    assert "PLAN CHECKS" in render_findings(lint_plan("Optimize k."))
