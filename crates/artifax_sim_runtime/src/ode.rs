//! Deterministic ODE integrators: fixed-step RK4 (+ grid-convergence index), adaptive DOPRI5 and L-stable ROS2.
//!
//! The right-hand side is `f(t, y) -> Result<dy, OdeFailure>` so a component's inner algebraic closure (index-1 DAE
//! stepping) can fail the whole integration closed.

use crate::scc_solver::{fd_jacobian, Lu};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum OdeFailure {
    NonFinite,
    StepSizeUnderflow,
    SingularJacobian,
    AlgebraicClosure,
}

pub type Rhs<'a> = dyn FnMut(f64, &[f64]) -> Result<Vec<f64>, OdeFailure> + 'a;

fn finite(v: &[f64]) -> bool {
    v.iter().all(|x| x.is_finite())
}

/// Classical fixed-step RK4 from t0 to t1 in `steps` equal steps.
pub fn rk4(f: &mut Rhs, t0: f64, t1: f64, y0: &[f64], steps: usize) -> Result<Vec<f64>, OdeFailure> {
    let n = y0.len();
    let steps = steps.max(1);
    let h = (t1 - t0) / steps as f64;
    let mut y = y0.to_vec();
    let mut tmp = vec![0.0; n];
    for k in 0..steps {
        let t = t0 + h * k as f64;
        let k1 = f(t, &y)?;
        for i in 0..n {
            tmp[i] = y[i] + 0.5 * h * k1[i];
        }
        let k2 = f(t + 0.5 * h, &tmp)?;
        for i in 0..n {
            tmp[i] = y[i] + 0.5 * h * k2[i];
        }
        let k3 = f(t + 0.5 * h, &tmp)?;
        for i in 0..n {
            tmp[i] = y[i] + h * k3[i];
        }
        let k4 = f(t + h, &tmp)?;
        for i in 0..n {
            y[i] += h / 6.0 * (k1[i] + 2.0 * k2[i] + 2.0 * k3[i] + k4[i]);
        }
        if !finite(&y) {
            return Err(OdeFailure::NonFinite);
        }
    }
    Ok(y)
}

/// RK4 at `steps` and `2*steps`; returns (fine solution, Roache GCI estimate = |y_2h - y_h| / (2^4 - 1) per component).
pub fn rk4_gci(f: &mut Rhs, t0: f64, t1: f64, y0: &[f64], steps: usize) -> Result<(Vec<f64>, Vec<f64>), OdeFailure> {
    let coarse = rk4(f, t0, t1, y0, steps)?;
    let fine = rk4(f, t0, t1, y0, 2 * steps)?;
    let gci = coarse.iter().zip(&fine).map(|(c, x)| (c - x).abs() / 15.0).collect();
    Ok((fine, gci))
}

/// Dormand-Prince 5(4) with PI-free standard step control.
pub fn dopri5(f: &mut Rhs, t0: f64, t1: f64, y0: &[f64], rtol: f64, atol: f64) -> Result<Vec<f64>, OdeFailure> {
    const C: [f64; 7] = [0.0, 0.2, 0.3, 0.8, 8.0 / 9.0, 1.0, 1.0];
    const A: [[f64; 6]; 7] = [
        [0.0; 6],
        [0.2, 0.0, 0.0, 0.0, 0.0, 0.0],
        [3.0 / 40.0, 9.0 / 40.0, 0.0, 0.0, 0.0, 0.0],
        [44.0 / 45.0, -56.0 / 15.0, 32.0 / 9.0, 0.0, 0.0, 0.0],
        [19372.0 / 6561.0, -25360.0 / 2187.0, 64448.0 / 6561.0, -212.0 / 729.0, 0.0, 0.0],
        [9017.0 / 3168.0, -355.0 / 33.0, 46732.0 / 5247.0, 49.0 / 176.0, -5103.0 / 18656.0, 0.0],
        [35.0 / 384.0, 0.0, 500.0 / 1113.0, 125.0 / 192.0, -2187.0 / 6784.0, 11.0 / 84.0],
    ];
    const B: [f64; 7] = [35.0 / 384.0, 0.0, 500.0 / 1113.0, 125.0 / 192.0, -2187.0 / 6784.0, 11.0 / 84.0, 0.0];
    const E: [f64; 7] = [
        71.0 / 57600.0, 0.0, -71.0 / 16695.0, 71.0 / 1920.0, -17253.0 / 339200.0, 22.0 / 525.0, -1.0 / 40.0,
    ];
    let n = y0.len();
    let span = t1 - t0;
    let mut t = t0;
    let mut y = y0.to_vec();
    let mut h = span / 100.0;
    let hmin = span.abs() * 1e-14;
    let mut guard = 0usize;
    while (t1 - t) * span.signum() > 0.0 {
        guard += 1;
        if guard > 1_000_000 {
            return Err(OdeFailure::StepSizeUnderflow);
        }
        if (t + h - t1) * span.signum() > 0.0 {
            h = t1 - t;
        }
        let mut k: Vec<Vec<f64>> = Vec::with_capacity(7);
        k.push(f(t, &y)?);
        let mut tmp = vec![0.0; n];
        for s in 1..7 {
            for i in 0..n {
                let mut acc = y[i];
                for j in 0..s {
                    acc += h * A[s][j] * k[j][i];
                }
                tmp[i] = acc;
            }
            k.push(f(t + C[s] * h, &tmp)?);
        }
        let mut ynew = vec![0.0; n];
        let mut err = 0.0f64;
        for i in 0..n {
            let mut acc = y[i];
            let mut e = 0.0;
            for s in 0..7 {
                acc += h * B[s] * k[s][i];
                e += h * E[s] * k[s][i];
            }
            ynew[i] = acc;
            let sc = atol + rtol * y[i].abs().max(acc.abs());
            err = err.max((e / sc).abs());
        }
        if !finite(&ynew) || err.is_nan() {
            return Err(OdeFailure::NonFinite);
        }
        if err <= 1.0 {
            t += h;
            y = ynew;
        }
        let fac = if err == 0.0 { 5.0 } else { (0.9 * libm::pow(err, -0.2)).clamp(0.2, 5.0) };
        h *= fac;
        if h.abs() < hmin {
            return Err(OdeFailure::StepSizeUnderflow);
        }
    }
    Ok(y)
}

/// Two-stage L-stable Rosenbrock method ROS2 (gamma = 1 + 1/sqrt(2)), fixed step, Jacobian by central differences.
pub fn ros2(f: &mut Rhs, t0: f64, t1: f64, y0: &[f64], steps: usize) -> Result<Vec<f64>, OdeFailure> {
    let n = y0.len();
    let steps = steps.max(1);
    let h = (t1 - t0) / steps as f64;
    let g = 1.0 + 1.0 / libm::sqrt(2.0);
    let mut y = y0.to_vec();
    for k in 0..steps {
        let t = t0 + h * k as f64;
        let fy = f(t, &y)?;
        let mut err: Option<OdeFailure> = None;
        let mut wrap = |x: &[f64]| match f(t, x) {
            Ok(v) => v,
            Err(e) => {
                err = Some(e);
                vec![f64::NAN; n]
            }
        };
        let jac = fd_jacobian(&mut wrap, &y, &fy);
        if let Some(e) = err {
            return Err(e);
        }
        let mut m = vec![0.0; n * n];
        for i in 0..n {
            for j in 0..n {
                m[i * n + j] = if i == j { 1.0 } else { 0.0 } - g * h * jac[i * n + j];
            }
        }
        let lu = Lu::factor(m, n).ok_or(OdeFailure::SingularJacobian)?;
        let k1 = lu.solve(&fy);
        let y1: Vec<f64> = (0..n).map(|i| y[i] + h * k1[i]).collect();
        let f1 = f(t + h, &y1)?;
        let rhs: Vec<f64> = (0..n).map(|i| f1[i] - 2.0 * k1[i]).collect();
        let k2 = lu.solve(&rhs);
        for i in 0..n {
            y[i] += 1.5 * h * k1[i] + 0.5 * h * k2[i];
        }
        if !finite(&y) {
            return Err(OdeFailure::NonFinite);
        }
    }
    Ok(y)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn decay(_t: f64, y: &[f64]) -> Result<Vec<f64>, OdeFailure> {
        Ok(vec![-2.0 * y[0]])
    }

    #[test]
    fn rk4_matches_exponential_decay() {
        let y = rk4(&mut decay, 0.0, 1.0, &[1.0], 200).unwrap();
        assert!((y[0] - libm::exp(-2.0)).abs() < 1e-10);
        let (fine, gci) = rk4_gci(&mut decay, 0.0, 1.0, &[1.0], 100).unwrap();
        assert!((fine[0] - libm::exp(-2.0)).abs() < 1e-10 && gci[0] < 1e-9);
    }

    #[test]
    fn dopri5_matches_oscillator() {
        let mut osc = |_t: f64, y: &[f64]| Ok(vec![y[1], -y[0]]);
        let y = dopri5(&mut osc, 0.0, 3.0, &[1.0, 0.0], 1e-10, 1e-12).unwrap();
        assert!((y[0] - libm::cos(3.0)).abs() < 1e-8);
    }

    #[test]
    fn ros2_is_stable_on_stiff_problem() {
        let mut stiff = |_t: f64, y: &[f64]| Ok(vec![-1.0e6 * (y[0] - 1.0)]);
        let y = ros2(&mut stiff, 0.0, 1.0, &[0.0], 20).unwrap();
        assert!((y[0] - 1.0).abs() < 1e-6);
    }

    #[test]
    fn nonfinite_rhs_fails_closed() {
        let mut blow = |_t: f64, y: &[f64]| Ok(vec![y[0] * y[0] * 1e300]);
        assert_eq!(rk4(&mut blow, 0.0, 1.0, &[1e10], 10).unwrap_err(), OdeFailure::NonFinite);
    }
}
