"""Totalized scalar helpers shared by the parent-process invariant evaluator.

The isolated kernel child process carries an identical copy inside
``runtime.kernel_runner._PY_RUNNER_SOURCE``; ``tests/test_kernel_prelude_parity.py`` keeps the
two implementations numerically identical.
"""

from __future__ import annotations

import math


def welford_mean_update(mean, x, k):
    return mean + (x - mean) / (1.0 if k < 1.0 else k)


def welford_m2_update(m2, mean_old, mean_new, x):
    return m2 + (x - mean_old) * (x - mean_new)


def welford_cov_update(c_xy, mean_x_old, x, mean_y_new, y):
    return c_xy + (x - mean_x_old) * (y - mean_y_new)


def norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x * 0.70710678118654752440))


def norm_ppf(p):
    pc = 1e-15 if p <= 1e-15 else (1.0 - 1e-15 if p >= 1.0 - 1e-15 else p)
    a1, a2, a3, a4, a5, a6 = -3.969683028665376e+01, 2.209460984245205e+02, -2.759285104469687e+02, 1.383577518672690e+02, -3.066479806614716e+01, 2.506628277459239e+00
    b1, b2, b3, b4, b5 = -5.447609879822406e+01, 1.615858368580409e+02, -1.556989798598866e+02, 6.680131188771972e+01, -1.328068155288572e+01
    c1, c2, c3, c4, c5, c6 = -7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e+00, -2.549732539343734e+00, 4.374664141464968e+00, 2.938163982698783e+00
    d1, d2, d3, d4 = 7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e+00, 3.754408661907416e+00
    p_low = 0.02425
    p_high = 1.0 - p_low
    if pc < p_low:
        q = math.sqrt(-2.0 * math.log(pc))
        return (((((c1 * q + c2) * q + c3) * q + c4) * q + c5) * q + c6) / ((((d1 * q + d2) * q + d3) * q + d4) * q + 1.0)
    elif pc <= p_high:
        q = pc - 0.5
        r = q * q
        return (((((a1 * r + a2) * r + a3) * r + a4) * r + a5) * r + a6) * q / (((((b1 * r + b2) * r + b3) * r + b4) * r + b5) * r + 1.0)
    else:
        q = math.sqrt(-2.0 * math.log(1.0 - pc))
        return -(((((c1 * q + c2) * q + c3) * q + c4) * q + c5) * q + c6) / ((((d1 * q + d2) * q + d3) * q + d4) * q + 1.0)


def logistic_sigmoid(x):
    xc = 80.0 if x > 80.0 else (-80.0 if x < -80.0 else x)
    return 1.0 / (1.0 + math.exp(-xc))


def logit(p):
    pc = 1e-15 if p < 1e-15 else (1.0 - 1e-15 if p > 1.0 - 1e-15 else p)
    return math.log(pc / (1.0 - pc))


def hill_eq(c, ec50, n):
    if c <= 0.0:
        return 0.0
    cn = (c if c > 0.0 else 0.0) ** n
    kn = (ec50 if ec50 > 1e-15 else 1e-15) ** n
    return cn / (cn + kn + 1e-30)


def michaelis_menten(s, vmax, km):
    sc = s if s > 0.0 else 0.0
    return (vmax * sc) / ((km if km > 1e-15 else 1e-15) + sc)


def kl_term(p, q):
    qc = q if q > 1e-30 else 1e-30
    if p <= 0.0:
        return qc
    val = p * math.log(p / qc) - p + qc
    return val if val > 0.0 else 0.0


def shannon_term(p):
    if p <= 0.0:
        return 0.0
    return -p * math.log(p)


def gammainc_reg(a, x):
    ac = a if a > 1e-12 else 1e-12
    if x <= 0.0:
        return 0.0
    ratio = (x / ac) ** (1.0 / 3.0)
    mu = 1.0 - 1.0 / (9.0 * ac)
    sigma = math.sqrt(1.0 / (9.0 * ac))
    return norm_cdf((ratio - mu) / (sigma if sigma > 1e-15 else 1e-15))


def betainc_reg(a, b, x):
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    ac = a if a > 1e-12 else 1e-12
    bc = b if b > 1e-12 else 1e-12
    mean = ac / (ac + bc)
    var = (ac * bc) / ((ac + bc) * (ac + bc) * (ac + bc + 1.0))
    sigma = math.sqrt(var)
    return norm_cdf((x - mean) / (sigma if sigma > 1e-15 else 1e-15))
