"""Sweep-7 C1/C2: one built-in constant table, Euler's number enclosed like pi, and static-model windows (zero LLM calls)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from hypo_verify.ir.function_registry import BUILTIN_CONSTANTS
from hypo_verify.nl.expressions import parse_and_validate_expr
from hypo_verify.nl.normalize import _reads_pointwise, _restates_builtin
from hypo_verify.research import meaningfulness as m
from tests.audit.authored import claim, core, eq, fn, q
from tests.test_edge_case_fixes import _run


def test_the_table_is_pi_and_e_euler():
    assert BUILTIN_CONSTANTS == ("pi", "e_euler")


@pytest.mark.parametrize("declared,free,text", [
    ({"x"}, {"x"}, "e_euler"),            # undeclared `e` is Euler's number
    ({"x", "e"}, {"x", "e"}, "e * x"),    # a declared `e` is the model's own quantity
])
def test_bare_e_means_euler_only_when_no_quantity_is_named_e(declared, free, text):
    value, diagnostics = parse_and_validate_expr("e * x", declared_symbols=frozenset(declared), collection="equations",
                                                 item_id="r")
    assert not diagnostics and value.free_symbols == frozenset(free) and text.split()[0] in value.normalized_text


@pytest.mark.parametrize("symbol,restated", [
    ({"name": "e", "role": "constant", "unit": "1", "value_expr": "2.718281828459045"}, True),
    ({"name": "e_euler", "role": "constant", "unit": "", "value_expr": ""}, True),
    ({"name": "e", "role": "constant", "unit": "C", "value_expr": "1.6e-19"}, False),
    ({"name": "e", "role": "constant", "unit": "1", "value_expr": "0.6"}, False),      # an eccentricity
    ({"name": "e", "role": "constant", "unit": "1", "value_expr": "2.7"}, False),
])
def test_only_a_restatement_of_the_constant_is_dropped(symbol, restated):
    assert _restates_builtin(symbol) is restated


@pytest.mark.parametrize("op,predicate,quantifier,exact", [
    ("max", "f <= 1", "forall_domain", True), ("max", "1 >= f", "forall_domain", True),
    ("max", "f >= 1", "exists_domain", True), ("max", "f >= 1", "forall_domain", False),
    ("min", "f >= 1", "forall_domain", True), ("min", "f <= 1", "forall_domain", False),
    ("max", "f - f <= 1", "forall_domain", False),
])
def test_an_extremum_is_read_pointwise_only_when_the_meaning_is_kept(op, predicate, quantifier, exact):
    item = SimpleNamespace(role="HYPOTHESIS_CLAIM", predicate_expr=predicate, quantifier=quantifier)
    assert _reads_pointwise(SimpleNamespace(id="f", op=op), [item]) is exact


# ---------------------------------------------------------------------------------------------------------------- pipeline
def _impulse(tmp_path, rhs: str, limit: str, *, window: tuple[str, str] | None = None, role: str = "independent_var",
             declare_e: bool = False):
    quote = rf"Does the normalized impulse response satisfy $r \le {limit}$ (dimensionless)"
    prompt = (rf"Consider $r = e \cdot \tau \exp(-\tau)$ (dimensionless), where $e$ is Euler's number and "
              rf"$\tau \in [0.2, 3.0]$ (dimensionless). " + quote + r" for all $\tau \in [0.2, 3.0]$ (dimensionless)?")
    quantities = [q("tau", "1", role, low="0.2", high="3.0", sign="positive"), q("r", "1", "observable")]
    if declare_e:
        quantities.append(q("e", "1", "parameter", value="2.718281828459045"))
    target, functionals = "r", []
    if window is not None:
        target, functionals = "r_max", [fn("r_max", "max", "r", lo=window[0], hi=window[1])]
    over = dict(independent_var="tau", horizon_low="0.2", horizon_high="3.0") if role == "independent_var" else {}
    form = core(problem_summary="replay", scientific_domain="MATHEMATICS", quantities=quantities, functionals=functionals,
                equations=[eq("r_def", "algebraic_explicit", "r", rhs)],
                claims=[claim(target, "<=", limit, quote, "1")], **over)
    certificate = _run(prompt, form, tmp_path).meaningfulness_certificate
    reports = [p.read_text(encoding="utf-8") for p in tmp_path.rglob("report.md")]
    verdict = certificate.model_dump(mode="json")["epistemic_verdict"]
    gates = m.meaningfulness_gates(certificate) if hasattr(certificate, "fidelity_audit") else {}
    return verdict, sum(gates.values()), "\n".join(reports)


@pytest.mark.parametrize("rhs", ["e_euler * tau * exp(-tau)", "e * tau * exp(-tau)"])
@pytest.mark.parametrize("limit,expected", [("1.001", "VERIFIED_DISCOVERY"), ("0.999", "VERIFIED_FALSIFICATION")])
def test_euler_models_certify_both_ways(tmp_path, rhs, limit, expected):
    assert _impulse(tmp_path, rhs, limit, role="sweep_param")[:2] == (expected, 8)


@pytest.mark.parametrize("window", [None, ("0.2", "3.0")])
def test_the_zero_margin_probe_compiles_and_stays_inconclusive(tmp_path, window):
    verdict, _, report = _impulse(tmp_path, "e * tau * exp(-tau)", "1.0", window=window)
    assert verdict == "INCONCLUSIVE_UNVERIFIED" and "BUDGET_EXHAUSTED" in report
    assert "TRAJECTORY_REDUCTION" not in report and "E_UNDEFINED_SYMBOL" not in report


@pytest.mark.parametrize("limit,expected", [("1.001", "VERIFIED_DISCOVERY"), ("0.999", "VERIFIED_FALSIFICATION")])
def test_a_horizon_equal_window_is_the_whole_domain(tmp_path, limit, expected):
    assert _impulse(tmp_path, "e_euler * tau * exp(-tau)", limit, window=("0.2", "3.0"))[:2] == (expected, 8)


@pytest.mark.parametrize("limit", ["0.9", "0.5"])
def test_a_narrower_window_is_never_widened_or_dropped(tmp_path, limit):
    # over [2, 3] the response peaks at 2/e = 0.74; over the whole domain it peaks at 1
    verdict, _, report = _impulse(tmp_path, "e_euler * tau * exp(-tau)", limit, window=("2.0", "3.0"))
    assert verdict == "INCONCLUSIVE_UNVERIFIED"
    assert "E_INVALID_FUNCTIONAL_SPEC" in report or "TRAJECTORY_REDUCTION_REQUIRES_DIFFERENTIATED_STATE" in report
    assert "LoweringError" not in report


@pytest.mark.parametrize("rhs", ["e_euler * tau", "e * tau"])
def test_a_claim_false_only_by_the_rounding_of_e_is_never_verified(tmp_path, rhs):
    # e = 2.71828182845904523536..., above the typed threshold, and tau reaches 1
    quote = r"Does $r \le 2.718281828459045$ (dimensionless) hold for all $\tau \in [0.5, 1.0]$ (dimensionless)"
    prompt = r"Consider $r$ built from Euler's number and $\tau \in [0.5, 1.0]$ (dimensionless). " + quote + "?"
    form = core(problem_summary="replay", scientific_domain="MATHEMATICS",
                quantities=[q("tau", "1", "sweep_param", low="0.5", high="1.0", sign="positive"), q("r", "1", "observable")],
                equations=[eq("r_def", "algebraic_explicit", "r", rhs)],
                claims=[claim("r", "<=", "2.718281828459045", quote, "1")])
    certificate = _run(prompt, form, tmp_path).meaningfulness_certificate
    assert certificate.model_dump(mode="json")["epistemic_verdict"] != "VERIFIED_DISCOVERY"


def _charge(tmp_path, value: str, limit: str):
    quote = rf"Does $F \le {limit}\ \text{{C}}$ hold for all $n \in [0.5, 1.0]$ (dimensionless)"
    prompt = (rf"A droplet carries $F = e n$ with elementary charge $e = {value}\ \text{{C}}$ and "
              r"$n \in [0.5, 1.0]$ (dimensionless). " + quote + "?")
    form = core(problem_summary="replay",
                quantities=[q("e", "C", "parameter", value=value, sign="positive"),
                            q("n", "1", "sweep_param", low="0.5", high="1.0", sign="positive"), q("F", "C", "observable")],
                equations=[eq("f_def", "algebraic_explicit", "F", "e * n")],
                claims=[claim("F", "<=", limit, quote, "C")])
    return _run(prompt, form, tmp_path)


def test_a_declared_elementary_charge_is_never_replaced_by_euler(tmp_path):
    _charge(tmp_path, "1.6e-19", "2e-19")
    sealed = "".join(p.read_text(encoding="utf-8") for p in tmp_path.rglob("sci_ir.json"))
    assert '"e_q"' in sealed and "e_euler" not in sealed and "2.718281828" not in sealed
    assert "1.600000e-19" in "".join(p.read_text(encoding="utf-8") for p in tmp_path.rglob("report.md"))


@pytest.mark.parametrize("limit,expected", [("2", "VERIFIED_DISCOVERY"), ("1", "VERIFIED_FALSIFICATION")])
def test_a_quantity_named_e_is_judged_with_its_own_value(tmp_path, limit, expected):
    certificate = _charge(tmp_path, "1.6", limit).meaningfulness_certificate
    assert certificate.model_dump(mode="json")["epistemic_verdict"] == expected
