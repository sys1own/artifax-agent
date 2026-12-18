"""Report typography: SI units as Unicode, formulas as LaTeX, and the web console's math handling (0 LLM calls).

Presentation only: the sealed IR, certificates and Vault records keep their ASCII ``mol/m^3`` and ``P_load <= 6.5``.
"""
from __future__ import annotations

import pathlib
import re

import pytest

from hypo_verify.research.typography import math_expression, math_inline, math_symbol, metric_label, pretty_unit
from tests import edge4_cases as c
from tests.test_edge_case_fixes import _run

INDEX = pathlib.Path(__file__).resolve().parents[1] / "hypo_verify" / "static" / "index.html"


@pytest.mark.parametrize("ascii_unit, pretty", [
    ("mol/m^3", "mol/m³"), ("mol/(m^3*s)", "mol/(m³·s)"), ("K^-1", "K⁻¹"), ("s^-1", "s⁻¹"), ("m^2/s", "m²/s"),
    ("W/(m^2*K^4)", "W/(m²·K⁴)"), ("ohm", "Ω"), ("A^2*ohm", "A²·Ω"), ("kg*m^2*s^-2", "kg·m²·s⁻²"), ("m^(1/2)", "m½"),
    ("K**2", "K²"),
    # already typeset or free of operators: unchanged
    ("1", "1"), ("1/K", "1/K"), ("K/J", "K/J"), ("W", "W"), ("m/s", "m/s"), ("Ohm", "Ohm"), ("mol/m³", "mol/m³"),
])
def test_si_units_are_typeset_without_a_raw_caret(ascii_unit, pretty):
    assert pretty_unit(ascii_unit) == pretty
    assert "^" not in pretty_unit(ascii_unit) and "**" not in pretty_unit(ascii_unit)


@pytest.mark.parametrize("expression, tex", [
    ("P_load <= 6.5", r"P_{\text{load}} \le 6.5"),
    ("not ((P_load <= 6.5))", r"\neg\, (P_{\text{load}} \le 6.5)"),
    ("(I_tot) = (V_s / (R_s + R_p))", r"I_{\text{tot}} = V_{s} / (R_{s} + R_{p})"),
    ("x^3 + 2*tau_T", r"x^{3} + 2 \cdot \tau_{T}"),
    ("u*tan(u) - sqrt(V**2 - u**2) <= 0.0", r"u \cdot \tan\left(u\right) - \sqrt{V^{2} - u^{2}} \le 0.0"),
    ("T_max <= 30.0 and u >= 0.1", r"T_{\text{max}} \le 30.0 \;\land\; u \ge 0.1"),
    ("1.55e-6 * lambda0", r"1.55 \times 10^{-6} \cdot \lambda_{0}"),
])
def test_formulas_become_latex(expression, tex):
    assert math_expression(expression) == tex
    assert math_inline(expression) == f"${tex}$"
    assert "^" not in re.sub(r"\^\{", "", math_inline(expression))  # every caret opens a braced exponent


def test_an_unreadable_formula_is_a_code_span_never_half_converted_tex():
    assert math_inline("a ? b") == "`a ? b`"
    assert math_inline("f(x") == "`f(x`"


@pytest.mark.parametrize("name, label", [
    ("I_tot", r"$I_{\text{tot}}$"), ("D_q", r"$D_{q}$"), ("V_oc", r"$V_{\text{oc}}$"), ("T_max", r"$T_{\text{max}}$"),
    ("tau_T", r"$\tau_{T}$"), ("x1", r"$x_{1}$"), ("peak_deceleration_g", "Peak deceleration g"),
])
def test_metric_names_are_symbols_not_title_cased_splits(name, label):
    assert metric_label(name) == label
    assert math_symbol("lambda0") == r"\lambda_{0}"


def test_report_units_hypothesis_and_metrics_are_typeset(tmp_path):
    report = _run(c.PARALLEL_PROMPT, c.parallel_form(), tmp_path).report
    assert "**Hypothesis:** $P_{\\text{load}} \\le 6.5$" in report
    assert "| $I_{\\text{tot}}$ | `I_tot` |" in report and "| I tot |" not in report
    assert "| Ω |" in report and "ohm" not in report.split("## 2.")[0]
    assert "`model:P_load`: $(P_{\\text{load}}) = " not in report  # redundant grouping is stripped
    assert "`not_h_user`: $\\neg\\, (P_{\\text{load}} \\le 6.5)$" in report


def test_report_has_no_raw_caret_in_unit_cells_or_math(tmp_path):
    report = _run(c.TOGGLE_PROMPT, c.toggle_form(), tmp_path).report
    assert "mol/m³" in report or "mol/(m³·s)" in report
    for line in report.splitlines():
        if line.startswith("|") or line.startswith("  - `"):
            assert "mol/m^3" not in line and "s^-1" not in line and "K^-1" not in line, line
    assert "FIXED_POINT_MULTIPLE_ROOTS" in report
    # the unit-bearing parameter lines of the sealed model are typeset too
    assert not re.search(r"\[[^\]]*\^[^\]]*\]", report)


@pytest.mark.serial
def test_ift_sensitivity_line_has_no_stray_markdown(tmp_path):
    from tests.test_unique_equilibrium import _run as run_unique
    report = run_unique("a unique stable equilibrium", "a - x").report
    assert "dx/dp:*" not in report and "dx*/dp" not in report
    assert "**IFT sensitivities** $\\partial x^{*}/\\partial p$:" in report


def test_typography_never_reaches_a_sealed_record(tmp_path):
    result = _run(c.TOGGLE_PROMPT, c.toggle_form(), tmp_path)
    assert result.blueprint.falsifiable_hypothesis == "x1 >= 0.1 and x1 <= 4.0 and x2 >= 0.2 and x2 <= 4.2"
    certificate = result.meaningfulness_certificate.model_dump_json()
    assert not re.search(r"[\u00b3\u207b\u00b2\u00b7\u03a9]", certificate)  # no typeset unit leaks into the receipt
    assert result.report.count("$") >= 2  # the typeset report is a separate rendering of the same facts


# ---------------------------------------------------------------------------------------------------------------------
# Web console
# ---------------------------------------------------------------------------------------------------------------------

def _page() -> str:
    return INDEX.read_text(encoding="utf-8")


def _function(page: str, name: str) -> str:
    start = page.index(f"function {name}(")
    return page[start:page.index("\n}\n", start) + 3]




