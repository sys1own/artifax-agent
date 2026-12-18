from __future__ import annotations

import pytest

from hypo_verify.research.global_opt import certified_global_extremum


def test_global_max_brackets_true_value_and_certifies():
    r = certified_global_extremum("1 - (x - 0.3)^2", {"x": (-1.0, 2.0)}, mode="max", abs_tol=1e-6)
    assert r.certified and r.lower <= 1.0 <= r.upper and r.upper - r.lower <= 1e-5
    assert abs(r.argext["x"] - 0.3) < 1e-2


def test_global_min_two_variables_with_multiple_local_minima():
    # f = (x^2 - 1)^2 + y^2 has two global minima (x = +-1, y = 0) with value 0.
    r = certified_global_extremum("(x*x - 1)^2 + y^2", {"x": (-2.0, 2.0), "y": (-1.0, 1.0)}, mode="min", abs_tol=1e-4)
    assert r.certified and r.lower <= 0.0 <= r.upper + 1e-12 and r.upper < 1e-3


def test_unresolved_when_budget_is_tiny_is_not_certified():
    r = certified_global_extremum("exp(x) - x*x*x*x", {"x": (-3.0, 3.0)}, mode="max", abs_tol=1e-12, max_boxes=8)
    assert not r.certified and r.lower <= r.upper


def test_fail_closed_on_unsupported_constructs():
    with pytest.raises(ValueError):
        certified_global_extremum("x ** 0.5", {"x": (0.0, 1.0)})
    with pytest.raises(ValueError):
        certified_global_extremum("gamma(x)", {"x": (0.5, 1.0)})
    with pytest.raises(ValueError):
        certified_global_extremum("x + 1", {"x": (0.0, 1.0), "y": (0.0, 1.0)})
