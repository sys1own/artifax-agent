"""v1.4 M4: `LOCK_NUMERIC_FIDELITY` must accept a unit typeset as a LaTeX text group (`0.25\\ \\text{mW}`).

Zero tokens. The unit-scale rule applies to the figure exactly as for plain `0.25 mW`; a changed value still fails.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from artifax_agent.service.lock import _normalize_text_units, check_numeric_fidelity


def _draft(*values: float):
    return SimpleNamespace(design_variables=[SimpleNamespace(name=f"x{i}", lo=0.0, hi=v) for i, v in enumerate(values)],
                           global_constants=[], objectives=[], constraints=[], governing_equations=[], physical_regime="")


@pytest.mark.parametrize("text, flat", [
    (r"0.25\ \text{mW}", "0.25 mW"), (r"0.39\ \text{pm}", "0.39 pm"), (r"5\,\mathrm{kPa}", "5 kPa"),
    (r"1.5~\text{m}", "1.5 m"),
])
def test_text_group_units_flatten(text, flat):
    assert _normalize_text_units(text) == flat


def test_faithful_si_scaled_locks_pass():
    goal = r"The probe power is 0.25\ \text{mW} and the sigma is 0.39\ \text{pm}."
    assert check_numeric_fidelity(_draft(2.5e-4, 3.9e-13), goal) == []


@pytest.mark.parametrize("wrong", [(2.5e-3, 3.9e-13), (2.5e-4, 3.9e-12), (2.5e-4,)])
def test_anti_gaming_changed_or_dropped_value_still_fails_closed(wrong):
    goal = r"The probe power is 0.25\ \text{mW} and the sigma is 0.39\ \text{pm}."
    assert check_numeric_fidelity(_draft(*wrong), goal)
