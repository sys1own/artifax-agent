"""Certified two-estimand probability contrast over seeded Monte Carlo replicates (`research`, layer 3).

A discrete-count claim such as "raising the noise from s1 to s2 raises ``P(C(s2) > C(s1))`` by at least ``delta``" compares two
probabilities estimated from the SAME replicate stream (common random numbers: replicate ``r`` of both estimands uses the same
base seed and replicate index, with disjoint draw streams per comparator). Each estimand is a Bernoulli indicator, so its
probability is bounded with the EXACT Clopper-Pearson interval (no normal or Hoeffding approximation). The contrast bound
combines the two intervals by the union bound, so it holds with probability >= ``1 - alpha`` whatever the dependence between the
estimands (common random numbers only tighten the Monte Carlo error; they are never relied on for coverage).

Verdict logic is one-sided and fail closed:

* ``SEPARATED_BELOW`` (certified false): the claim ``P_a - P_b >= delta`` is refuted because the UPPER end of the certified
  difference interval is below ``delta``. A true claim is refuted only with probability <= ``alpha``.
* ``SEPARATED_ABOVE`` (certified true): the LOWER end is at or above ``delta``.
* ``UNDECIDED``: the interval straddles ``delta``. No verdict; the caller must report INCONCLUSIVE, never guess.

No elementary approximation of ``erf`` / ``normal_cdf`` is used here: the success probabilities that drive the draws are computed
by the registry's ``erf`` (``math.erf`` in kernels, the native ``erf`` in the evaluator); this module only consumes indicators.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Iterable, Literal, Mapping

from hypo_verify import _native

ContrastStatus = Literal["SEPARATED_ABOVE", "SEPARATED_BELOW", "UNDECIDED"]

#: Exact-integer slack when recovering a success count from a native sample mean of a 0/1 observable.
_COUNT_SLACK = 1e-6


class ContrastError(ValueError):
    """The indicators or the native result cannot support a certified contrast (fail closed)."""


@dataclass(frozen=True)
class ProbabilityEstimate:
    successes: int
    trials: int
    lo: float
    hi: float

    @property
    def point(self) -> float:
        return self.successes / self.trials


@dataclass(frozen=True)
class ContrastCertificate:
    """``claim``: ``P_a - P_b >= delta``. ``diff_lo``/``diff_hi`` enclose the true difference with probability >= 1 - alpha."""

    a: ProbabilityEstimate
    b: ProbabilityEstimate
    delta: float
    alpha: float
    diff_lo: float
    diff_hi: float
    status: ContrastStatus

    @property
    def refutes_claim(self) -> bool:
        return self.status == "SEPARATED_BELOW"

    @property
    def supports_claim(self) -> bool:
        return self.status == "SEPARATED_ABOVE"


def clopper_pearson(successes: int, trials: int, alpha: float) -> ProbabilityEstimate:
    """Exact two-sided Clopper-Pearson interval at coverage ``1 - alpha`` (native regularized-incomplete-beta inversion)."""
    if trials < 1 or not 0 <= successes <= trials:
        raise ContrastError("CONTRAST_COUNTS_INVALID")
    if not 0.0 < alpha < 1.0:
        raise ContrastError("CONTRAST_ALPHA_INVALID")
    lo, hi = _native.py_clopper_pearson_ci(int(successes), int(trials), float(alpha))
    if not (math.isfinite(lo) and math.isfinite(hi) and 0.0 <= lo <= successes / trials <= hi <= 1.0):
        raise ContrastError("CONTRAST_INTERVAL_UNCERTIFIED")
    return ProbabilityEstimate(int(successes), int(trials), float(lo), float(hi))


def estimate_from_indicators(indicators: Iterable[float], alpha: float) -> ProbabilityEstimate:
    values = list(indicators)
    if any(v not in (0.0, 1.0) for v in values):
        raise ContrastError("CONTRAST_INDICATOR_NOT_BERNOULLI")
    return clopper_pearson(int(sum(values)), len(values), alpha)


def certify_contrast(a: ProbabilityEstimate, b: ProbabilityEstimate, delta: float, *, alpha: float) -> ContrastCertificate:
    """Certify ``P_a - P_b >= delta`` from two estimates that were each built at level ``alpha / 2`` (union bound)."""
    if a.trials != b.trials:
        raise ContrastError("CONTRAST_REPLICATE_COUNT_MISMATCH")
    if not math.isfinite(delta):
        raise ContrastError("CONTRAST_THRESHOLD_NONFINITE")
    diff_lo, diff_hi = a.lo - b.hi, a.hi - b.lo
    if diff_hi < delta:
        status: ContrastStatus = "SEPARATED_BELOW"
    elif diff_lo >= delta:
        status = "SEPARATED_ABOVE"
    else:
        status = "UNDECIDED"
    return ContrastCertificate(a, b, float(delta), float(alpha), diff_lo, diff_hi, status)


def certify_indicator_contrast(
    indicators_a: Iterable[float], indicators_b: Iterable[float], delta: float, *, alpha: float = 0.05
) -> ContrastCertificate:
    """Contrast two Bernoulli indicator streams recorded on the same replicates."""
    half = alpha / 2.0
    return certify_contrast(estimate_from_indicators(indicators_a, half), estimate_from_indicators(indicators_b, half),
                            delta, alpha=alpha)


def _is_indicator_expr(node: object) -> bool:
    """True only for expressions that are 0/1 by construction: ``step(...)``, ``if(cond, 1, 0)`` or ``1 - <indicator>``.

    The native summary exposes only a mean, so a success count may be recovered from it only when the observable cannot take any
    other value; a mean of ``k/n`` from, say, a constant 0.5 must never be read as ``k`` successes.
    """
    if not isinstance(node, dict):
        return False
    if node.get("kind") == "unary" and node.get("op") == "step":
        return True
    if node.get("kind") == "binary" and node.get("op") == "sub":  # the complement of an indicator is an indicator
        left = node.get("lhs")
        return (isinstance(left, dict) and left.get("kind") == "const" and left.get("value") == 1
                and _is_indicator_expr(node.get("rhs")))
    if node.get("kind") == "if_then_else":
        def const(branch: object) -> float | None:
            return float(branch["value"]) if isinstance(branch, dict) and branch.get("kind") == "const" and "value" in branch else None
        return {const(node.get("then_branch")), const(node.get("else_branch"))} == {0.0, 1.0}
    return False


def indicator_counts_from_native(sci_ir_json: str, observables: Iterable[str]) -> tuple[int, dict[str, int]]:
    """Run the native seeded MC solver on a sealed SciIR and recover the exact success count of each 0/1 observable.

    Replicates are the CRN replicate indices ``0..n-1`` of the SciIR's ``base_seed``. Fails closed unless each named observable
    exists, its mean is a finite multiple of ``1/n`` (so it really is a 0/1 indicator mean), and nothing is NaN.
    """
    ir = json.loads(sci_ir_json)
    slots = {o["target"]: int(o["target_slot"]) for o in ir.get("observables", [])}
    wanted = list(observables)
    if any(w not in slots for w in wanted):
        raise ContrastError("CONTRAST_OBSERVABLE_UNBOUND")
    exprs = {o["target"]: o.get("expr") for o in ir.get("observables", [])}
    if not all(_is_indicator_expr(exprs[w]) for w in wanted):
        raise ContrastError("CONTRAST_OBSERVABLE_NOT_STRUCTURAL_INDICATOR")
    summary = json.loads(_native.py_solve_sciir_mc(sci_ir_json))
    n = int(summary["replicates"])
    raw_means = summary["observable_means"]
    if any(slots[w] >= len(raw_means) for w in wanted):
        raise ContrastError("CONTRAST_OBSERVABLE_UNBOUND")
    # the native summary is indexed by observable SLOT, not by position in the SciIR observable list
    # a NaN draw (rand_binomial with p outside [0, 1]) serialises as JSON null: treat it as non-finite, never as a number
    means: Mapping[str, float] = {w: math.nan if raw_means[slots[w]] is None else float(raw_means[slots[w]]) for w in wanted}
    counts: dict[str, int] = {}
    for w in wanted:
        mean = means[w]
        if not math.isfinite(mean) or not -_COUNT_SLACK <= mean <= 1.0 + _COUNT_SLACK:
            raise ContrastError("CONTRAST_INDICATOR_NOT_BERNOULLI")
        k = round(mean * n)
        if abs(mean * n - k) > _COUNT_SLACK * max(1, n) or not 0 <= k <= n:
            raise ContrastError("CONTRAST_INDICATOR_NOT_BERNOULLI")
        counts[w] = k
    return n, counts


def certify_native_contrast(
    sci_ir_json: str, observable_a: str, observable_b: str, delta: float, *, alpha: float = 0.05
) -> ContrastCertificate:
    """Native, offline, zero-LLM contrast of two indicator observables of one sealed MONTE_CARLO SciIR."""
    n, counts = indicator_counts_from_native(sci_ir_json, (observable_a, observable_b))
    half = alpha / 2.0
    return certify_contrast(clopper_pearson(counts[observable_a], n, half), clopper_pearson(counts[observable_b], n, half),
                            delta, alpha=alpha)
