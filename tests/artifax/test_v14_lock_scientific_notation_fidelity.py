"""v1.4 M3: `LOCK_NUMERIC_FIDELITY` must accept faithful locks of scientific notation and fractional exponents.

Zero tokens. A goal that writes `2.5 \\times 10^{-7}` states ONE number (2.5e-7), and `K^{5/4}` states a unit power, not
the values 5 and 4. Anti-gaming: a changed or dropped value still fails closed.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from artifax_agent.service.lock import _normalize_scientific_notation, check_numeric_fidelity


def _draft(*values: float, constants: tuple[tuple[str, float], ...] = ()):
    dvs = [SimpleNamespace(name=f"x{i}", lo=0.0, hi=v) for i, v in enumerate(values)]
    return SimpleNamespace(design_variables=dvs, global_constants=[SimpleNamespace(name=n, value=v) for n, v in constants],
                           objectives=[], constraints=[], governing_equations=[], physical_regime="")


@pytest.mark.parametrize("written, value", [
    (r"2.5 \times 10^{-7}", 2.5e-7), (r"2.5\times10^{-7}", 2.5e-7), (r"2.5 \cdot 10^{-7}", 2.5e-7),
    ("2.5 x 10^-7", 2.5e-7), ("1.75 * 10^{-12}", 1.75e-12), ("3.0\u00d710^{4}", 3.0e4),
])
def test_scientific_literal_is_one_number(written, value):
    assert float(_normalize_scientific_notation(f"{written}").strip()) == pytest.approx(value)
    goal = f"The sensor floor is {written} m and nothing else."
    assert check_numeric_fidelity(_draft(value), goal) == []


def test_fractional_exponents_are_not_goal_values():
    goal = (r"The film coefficient is h = 4.0 W/(m^2 K^{5/4}) and the exponent K^{-5/4} and K^(-5/4) and s^{1/2} apply; "
            "the width is 0.3 m.")
    assert check_numeric_fidelity(_draft(0.3, constants=(("h", 4.0),)), goal) == []


def test_anti_gaming_changed_scientific_value_still_fails_closed():
    goal = r"The sensor floor is 2.5 \times 10^{-7} m."
    for wrong in (2.5e-6, 2.5e-8, 2.5, 1e-7, 10.0):
        assert check_numeric_fidelity(_draft(wrong), goal), wrong


def test_anti_gaming_a_real_fraction_outside_an_exponent_is_still_checked():
    goal = "The duty cycle is 100/1089 of the period."
    assert check_numeric_fidelity(_draft(6.38e-26), goal)
    assert check_numeric_fidelity(_draft(100 / 1089), goal) == []
