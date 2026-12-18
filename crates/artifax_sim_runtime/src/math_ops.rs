//! Deterministic IEEE-754 intrinsics backed by pure-Rust `libm` (bit-identical across platforms).
//!
//! Every function is total: it never panics and never raises; an undefined result is NaN (or a signed infinity where
//! IEEE-754 prescribes one) and propagates to the point's `EvalStatus::NonFiniteNumeric`. `min`, `max`, `clamp` and
//! `step` propagate NaN instead of silently discarding it (unlike `f64::min` / `f64::max`).

#[inline]
pub fn nan() -> f64 {
    f64::NAN
}

// ------------------------------------------------------------------------------------------- comparisons
#[inline]
pub fn min(a: f64, b: f64) -> f64 {
    if a.is_nan() || b.is_nan() {
        f64::NAN
    } else if a <= b {
        a
    } else {
        b
    }
}

#[inline]
pub fn max(a: f64, b: f64) -> f64 {
    if a.is_nan() || b.is_nan() {
        f64::NAN
    } else if a >= b {
        a
    } else {
        b
    }
}

/// `clamp(x, lo, hi) = min(hi, max(lo, x))` with NaN propagation (never panics when lo > hi).
#[inline]
pub fn clamp(x: f64, lo: f64, hi: f64) -> f64 {
    min(hi, max(lo, x))
}

/// Heaviside step with step(0) = 1; NaN in, NaN out.
#[inline]
pub fn step(x: f64) -> f64 {
    if x.is_nan() {
        f64::NAN
    } else if x >= 0.0 {
        1.0
    } else {
        0.0
    }
}

#[inline]
pub fn abs(x: f64) -> f64 {
    libm::fabs(x)
}

// ----------------------------------------------------------------------------------------- arithmetic
#[inline]
pub fn pow(a: f64, b: f64) -> f64 {
    libm::pow(a, b)
}

#[inline]
pub fn exp(x: f64) -> f64 {
    libm::exp(x)
}

/// Natural logarithm: ln(0) = -inf, ln(x < 0) = NaN.
#[inline]
pub fn ln(x: f64) -> f64 {
    libm::log(x)
}

#[inline]
pub fn log(x: f64) -> f64 {
    libm::log(x)
}

#[inline]
pub fn log10(x: f64) -> f64 {
    libm::log10(x)
}

#[inline]
pub fn sqrt(x: f64) -> f64 {
    libm::sqrt(x)
}

#[inline]
pub fn sin(x: f64) -> f64 {
    libm::sin(x)
}

#[inline]
pub fn cos(x: f64) -> f64 {
    libm::cos(x)
}

#[inline]
pub fn tan(x: f64) -> f64 {
    libm::tan(x)
}

#[inline]
pub fn sinh(x: f64) -> f64 {
    libm::sinh(x)
}

#[inline]
pub fn cosh(x: f64) -> f64 {
    libm::cosh(x)
}

#[inline]
pub fn tanh(x: f64) -> f64 {
    libm::tanh(x)
}

#[inline]
pub fn erf(x: f64) -> f64 {
    libm::erf(x)
}

/// `erfc(x) = 1 - erf(x)`, the exact composite Falsum certifies (not a separate approximation).
#[inline]
pub fn erfc(x: f64) -> f64 {
    1.0 - libm::erf(x)
}

#[inline]
pub fn normal_cdf(x: f64) -> f64 {
    0.5 * (1.0 + libm::erf(x / libm::sqrt(2.0)))
}

#[inline]
pub fn norm_cdf(x: f64) -> f64 {
    normal_cdf(x)
}

#[inline]
pub fn logistic_sigmoid(x: f64) -> f64 {
    1.0 / (1.0 + libm::exp(-x))
}

#[inline]
pub fn kl_term(p: f64, q: f64) -> f64 {
    p * libm::log(p / q)
}

#[inline]
pub fn hill_eq(x: f64, k: f64, n: f64) -> f64 {
    let xn = libm::pow(x, n);
    xn / (libm::pow(k, n) + xn)
}

#[inline]
pub fn michaelis_menten(s: f64, vmax: f64, km: f64) -> f64 {
    vmax * s / (km + s)
}

// ------------------------------------------------------------------------- tri-state predicates (1 / 0 / NaN)
#[inline]
fn tri(cond: bool, a: f64, b: f64) -> f64 {
    if a.is_nan() || b.is_nan() {
        f64::NAN
    } else if cond {
        1.0
    } else {
        0.0
    }
}

#[inline]
pub fn cmp_lt(a: f64, b: f64) -> f64 {
    tri(a < b, a, b)
}
#[inline]
pub fn cmp_le(a: f64, b: f64) -> f64 {
    tri(a <= b, a, b)
}
#[inline]
pub fn cmp_gt(a: f64, b: f64) -> f64 {
    tri(a > b, a, b)
}
#[inline]
pub fn cmp_ge(a: f64, b: f64) -> f64 {
    tri(a >= b, a, b)
}
#[inline]
pub fn cmp_eq(a: f64, b: f64) -> f64 {
    tri(a == b, a, b)
}
#[inline]
pub fn cmp_ne(a: f64, b: f64) -> f64 {
    tri(a != b, a, b)
}

#[inline]
pub fn p_and(a: f64, b: f64) -> f64 {
    if a.is_nan() || b.is_nan() {
        f64::NAN
    } else if a != 0.0 && b != 0.0 {
        1.0
    } else {
        0.0
    }
}

#[inline]
pub fn p_or(a: f64, b: f64) -> f64 {
    if a.is_nan() || b.is_nan() {
        f64::NAN
    } else if a != 0.0 || b != 0.0 {
        1.0
    } else {
        0.0
    }
}

#[inline]
pub fn p_not(a: f64) -> f64 {
    if a.is_nan() {
        f64::NAN
    } else if a != 0.0 {
        0.0
    } else {
        1.0
    }
}

#[inline]
pub fn implies(a: f64, b: f64) -> f64 {
    p_or(p_not(a), b)
}

/// `if pred then a else b`; an undecidable (NaN) predicate yields NaN.
#[inline]
pub fn select(pred: f64, a: f64, b: f64) -> f64 {
    if pred.is_nan() {
        f64::NAN
    } else if pred != 0.0 {
        a
    } else {
        b
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn min_max_clamp_step_propagate_nan() {
        assert!(min(f64::NAN, 1.0).is_nan() && min(1.0, f64::NAN).is_nan());
        assert!(max(f64::NAN, 1.0).is_nan() && max(1.0, f64::NAN).is_nan());
        assert!(clamp(f64::NAN, 0.0, 1.0).is_nan() && clamp(0.5, f64::NAN, 1.0).is_nan());
        assert!(step(f64::NAN).is_nan());
        assert_eq!(step(0.0), 1.0);
        assert_eq!(step(-1e-300), 0.0);
        assert_eq!(clamp(5.0, 0.0, 1.0), 1.0);
        assert_eq!(clamp(-5.0, 0.0, 1.0), 0.0);
        assert_eq!(clamp(0.5, 1.0, 0.0), 0.0); // inverted bounds never panic (unlike f64::clamp)
    }

    #[test]
    fn domain_edges_are_ieee() {
        assert_eq!(ln(0.0), f64::NEG_INFINITY);
        assert!(ln(-1.0).is_nan() && sqrt(-1.0).is_nan() && log10(-2.0).is_nan());
        assert!(pow(-8.0, 1.0 / 3.0).is_nan());
        assert_eq!(pow(0.0, -1.0), f64::INFINITY);
        assert_eq!(exp(1000.0), f64::INFINITY);
        assert_eq!(erfc(0.0), 1.0);
        assert!((normal_cdf(0.0) - 0.5).abs() < 1e-16);
    }

    #[test]
    fn predicates_are_tristate() {
        assert_eq!(cmp_lt(1.0, 2.0), 1.0);
        assert!(cmp_lt(f64::NAN, 2.0).is_nan());
        assert!(select(f64::NAN, 1.0, 2.0).is_nan());
        assert_eq!(select(0.0, 1.0, 2.0), 2.0);
        assert_eq!(implies(0.0, 0.0), 1.0);
        assert_eq!(p_and(1.0, 0.0), 0.0);
    }
}
