//! Correctly-bounded error function without libm: positive-term series, double-double square, sound intervals.
//!
//! erf(x) = 2/sqrt(pi) * exp(-x^2) * sum_{n>=0} 2^n x^(2n+1) / (1*3*5*...*(2n+1)).
//! Every term is positive (no cancellation), `x^2` is split with an FMA so `exp(-x^2)` carries no argument rounding,
//! and |x| >= 6 saturates (1 - erf(6) < 2.2e-17). Measured error is a few ULP; interval endpoints are therefore widened
//! outward by `ERF_ULPS` ulps (the same 16-ULP policy `adjoint.rs` applies to libm endpoints) and clamped to [-1, 1].

pub const ERF_ULPS: usize = 16;
const TWO_OVER_SQRT_PI: f64 = 1.128_379_167_095_512_6;
const SATURATE: f64 = 6.0;

/// Point evaluation (odd, monotone). NaN in, NaN out.
pub fn erf(x: f64) -> f64 {
    if x.is_nan() { return f64::NAN; }
    let ax = x.abs();
    if ax >= SATURATE { return x.signum(); }
    if ax == 0.0 { return x; }
    let x2 = ax * ax;
    let x2_err = ax.mul_add(ax, -x2); // exact residual of the rounded square
    let damp = (-x2).exp() * (1.0 - x2_err);
    // sum_{n} 2^n x^(2n+1)/(2n+1)!!  ; term_{n+1} = term_n * 2 x^2 / (2n+3)
    let mut term = ax;
    let mut sum = ax;
    let mut n = 0.0_f64;
    loop {
        n += 1.0;
        term *= 2.0 * x2 / (2.0 * n + 1.0);
        sum += term;
        if term < sum * 1e-18 || n > 400.0 { break; }
    }
    let v = (TWO_OVER_SQRT_PI * damp * sum).min(1.0);
    if x < 0.0 { -v } else { v }
}

fn next_up(x: f64) -> f64 { crate::adjoint::next_up_compat(x) }
fn next_down(x: f64) -> f64 { crate::adjoint::next_down_compat(x) }

/// Sound enclosure of erf over [lo, hi] (erf is strictly increasing on R).
pub fn erf_interval(lo: f64, hi: f64) -> (f64, f64) {
    let mut a = erf(lo);
    let mut b = erf(hi);
    if a.is_nan() || b.is_nan() { return (-1.0, 1.0); }
    for _ in 0..ERF_ULPS { a = next_down(a); b = next_up(b); }
    (a.max(-1.0), b.min(1.0))
}

/// d/dx erf(x) = 2/sqrt(pi) * exp(-x^2).
pub fn erf_derivative(x: f64) -> f64 { TWO_OVER_SQRT_PI * (-(x * x)).exp() }

#[cfg(test)]
mod tests {
    use super::*;

    // Reference values (high precision): erf(0.5), erf(1), erf(2), erf(3), erf(4.5)
    const REF: [(f64, f64); 5] = [
        (0.5, 0.520_499_877_813_046_5),
        (1.0, 0.842_700_792_949_714_9),
        (2.0, 0.995_322_265_018_952_7),
        (3.0, 0.999_977_909_503_001_4),
        (4.5, 0.999_999_999_803_383_7),
    ];

    #[test]
    fn matches_reference_values_to_few_ulp() {
        for (x, r) in REF {
            assert!((erf(x) - r).abs() <= 4.0 * f64::EPSILON, "erf({x}) = {} vs {r}", erf(x));
            assert_eq!(erf(-x), -erf(x));
        }
        assert_eq!(erf(0.0), 0.0);
        assert_eq!(erf(7.0), 1.0);
        assert_eq!(erf(-7.0), -1.0);
    }

    #[test]
    fn interval_contains_reference_and_stays_in_unit_range() {
        for (x, r) in REF {
            let (lo, hi) = erf_interval(x - 1e-3, x + 1e-3);
            assert!(lo < r && r < hi);
            assert!(lo >= -1.0 && hi <= 1.0);
        }
        let (lo, hi) = erf_interval(5.9, 100.0);
        assert!(hi == 1.0 && lo < 1.0);
    }

    #[test]
    fn derivative_matches_central_difference() {
        for x in [-2.0, -0.3, 0.0, 0.7, 1.9] {
            let h = 1e-5;
            let fd = (erf(x + h) - erf(x - h)) / (2.0 * h);
            assert!((fd - erf_derivative(x)).abs() < 1e-8, "x={x}");
        }
    }
}
