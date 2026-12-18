//! Reverse-Mode Adjoint HIN Symbolic Differentiation & Jacobian Spectrum Analysis.
//!
//! Reflects the Holographic Interaction Net along its boundary ports to compute
//! exact symbolic partial derivatives df_i / dx_j, evaluates the Jacobian matrix
//! J(x, p) with the Python GIL released, and computes the eigenvalue spectrum,
//! spectral radius rho(J), and stiffness ratio using `nalgebra`.

use std::collections::HashMap;

use nalgebra::DMatrix;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use serde::{Deserialize, Serialize};

use crate::holographic_hin::CselExpr;

pub fn next_up_compat(x: f64) -> f64 {
    if x.is_nan() || x == f64::INFINITY { return x; }
    if x == 0.0 { return f64::from_bits(1); }
    let bits = x.to_bits();
    f64::from_bits(if x > 0.0 { bits + 1 } else { bits - 1 })
}

pub fn next_down_compat(x: f64) -> f64 { -next_up_compat(-x) }

#[cfg(test)]
mod interval_tests {
    use super::*;

    #[test]
    fn portable_ieee_neighbors() {
        for zero in [0.0, -0.0] {
            assert_eq!(next_up_compat(zero).to_bits(), 1);
            assert_eq!(next_down_compat(zero), -f64::from_bits(1));
        }
        assert_eq!(next_up_compat(-f64::from_bits(1)), -0.0);
        assert_eq!(next_up_compat(f64::MAX), f64::INFINITY);
        assert_eq!(next_down_compat(-f64::MAX), f64::NEG_INFINITY);
        assert_eq!(next_up_compat(f64::NEG_INFINITY), -f64::MAX);
        assert_eq!(next_down_compat(f64::INFINITY), f64::MAX);
        assert_eq!(next_up_compat(f64::INFINITY), f64::INFINITY);
        assert!(next_up_compat(f64::NAN).is_nan());
    }

    #[test]
    fn interval_arithmetic_and_singularities() {
        let a = IntervalF64::point(0.1).add(IntervalF64::point(0.2));
        assert!(a.lo <= 0.3 && a.hi > 0.3);
        let b = IntervalF64 { lo: -2.0, hi: 3.0 }.mul(IntervalF64 { lo: -4.0, hi: 5.0 });
        assert!(b.lo <= -12.0 && b.hi >= 15.0);
        let c = a.div(IntervalF64 { lo: -1.0, hi: 1.0 });
        assert_eq!((c.lo, c.hi), (f64::NEG_INFINITY, f64::INFINITY));
        let d = IntervalF64::point(0.0).mul(IntervalF64::point(f64::INFINITY));
        assert_eq!((d.lo, d.hi), (f64::NEG_INFINITY, f64::INFINITY));
        let missing = CselExpr::Symbol { name: "missing".into() };
        assert!(eval_interval(&missing, &HashMap::new()).is_err());
    }
}

#[derive(Clone, Copy, Debug, Serialize, Deserialize)]
pub struct IntervalF64 { pub lo: f64, pub hi: f64 }

impl IntervalF64 {
    pub fn point(x: f64) -> Self { Self { lo: x, hi: x } }
    fn outward(lo: f64, hi: f64) -> Self {
        if lo.is_nan() || hi.is_nan() {
            return Self { lo: f64::NEG_INFINITY, hi: f64::INFINITY };
        }
        Self { lo: next_down_compat(lo), hi: next_up_compat(hi) }
    }
    pub fn add(self, rhs: Self) -> Self { Self::outward(self.lo + rhs.lo, self.hi + rhs.hi) }
    pub fn sub(self, rhs: Self) -> Self { Self::outward(self.lo - rhs.hi, self.hi - rhs.lo) }
    pub fn mul(self, rhs: Self) -> Self {
        let p = [self.lo * rhs.lo, self.lo * rhs.hi, self.hi * rhs.lo, self.hi * rhs.hi];
        if p.iter().any(|x| x.is_nan()) {
            return Self { lo: f64::NEG_INFINITY, hi: f64::INFINITY };
        }
        Self::outward(p.iter().copied().fold(f64::INFINITY, f64::min),
                      p.iter().copied().fold(f64::NEG_INFINITY, f64::max))
    }
    /// Exact range of |x| over the interval: endpoint selection only, so no outward rounding is needed.
    pub fn abs(self) -> Self {
        if self.lo >= 0.0 { self }
        else if self.hi <= 0.0 { Self { lo: -self.hi, hi: -self.lo } }
        else { Self { lo: 0.0, hi: self.lo.abs().max(self.hi.abs()) } }
    }
    pub fn div(self, rhs: Self) -> Self {
        if rhs.lo <= 0.0 && rhs.hi >= 0.0 {
            return Self { lo: f64::NEG_INFINITY, hi: f64::INFINITY };
        }
        self.mul(Self::outward(1.0 / rhs.hi, 1.0 / rhs.lo))
    }
}

/// Sound range of sin/cos over [a.lo, a.hi]: endpoints plus critical points (with a safety margin), else [-1, 1].
fn iv_trig(a: IntervalF64, is_sin: bool) -> IntervalF64 {
    use std::f64::consts::{FRAC_PI_2, PI};
    let full = IntervalF64 { lo: -1.0, hi: 1.0 };
    if !a.lo.is_finite() || !a.hi.is_finite() || a.hi - a.lo >= 2.0 * PI || a.lo.abs().max(a.hi.abs()) > 1.0e6 { return full; }
    let f = |x: f64| if is_sin { x.sin() } else { x.cos() };
    let delta = 1.0e-9;
    let has = |offset: f64| {
        let k = ((a.lo - delta - offset) / (2.0 * PI)).ceil();
        offset + k * 2.0 * PI <= a.hi + delta
    };
    let (max_off, min_off) = if is_sin { (FRAC_PI_2, -FRAC_PI_2) } else { (0.0, PI) };
    let (e1, e2) = (f(a.lo), f(a.hi));
    let mut lo = e1.min(e2);
    let mut hi = e1.max(e2);
    if has(max_off) { hi = 1.0; }
    if has(min_off) { lo = -1.0; }
    let mut out = IntervalF64 { lo, hi };
    for _ in 0..16 { out = IntervalF64::outward(out.lo, out.hi); }
    IntervalF64 { lo: out.lo.max(-1.0), hi: out.hi.min(1.0) }
}

/// Value of a variable-free exponent: a literal, a signed literal (`-3.5`) or an exact constant ratio (`-(7.0/2.0)`, `1/3`).
/// Anything containing a symbol or call is not constant here, and a non-finite result is refused.
pub(crate) fn const_value(expr: &CselExpr) -> Option<f64> {
    let v = match expr {
        CselExpr::Literal { value } => *value,
        CselExpr::Unary { op, arg } if op == "-" || op == "neg" => -const_value(arg)?,
        CselExpr::Unary { op, arg } if op == "+" => const_value(arg)?,
        CselExpr::Binary { op, left, right } => {
            let (a, b) = (const_value(left)?, const_value(right)?);
            match op.as_str() { "+" => a + b, "-" => a - b, "*" => a * b, "/" if b != 0.0 => a / b, _ => return None }
        }
        _ => return None,
    };
    v.is_finite().then_some(v)
}

/// a^c for a constant exponent c: integer powers by outward-rounded multiplication (even powers keep the [0, .] floor),
/// negative integers by division, non-integer c only for a strictly positive base (monotone, 16-ULP widened).
fn iv_pow_const(a: IntervalF64, exponent: &CselExpr) -> Result<IntervalF64, String> {
    let c = match const_value(exponent) {
        Some(c) => c,
        None if matches!(exponent, CselExpr::Literal { .. }) => return Err("unsupported non-finite exponent".into()),
        None => return Err("unsupported non-constant exponent".into()),
    };
    if !c.is_finite() { return Err("unsupported non-finite exponent".into()); }
    if c == c.round() && c.abs() <= 64.0 {
        let n = c.abs() as u32;
        let mut acc = IntervalF64::point(1.0);
        for _ in 0..n { acc = acc.mul(a); }
        if n % 2 == 0 && n > 0 {
            let m = a.lo.abs().max(a.hi.abs());
            let top = (0..n).fold(IntervalF64::point(1.0), |r, _| r.mul(IntervalF64::point(m))).hi;
            let bottom = if a.lo <= 0.0 && a.hi >= 0.0 { 0.0 } else {
                let s = a.lo.abs().min(a.hi.abs());
                (0..n).fold(IntervalF64::point(1.0), |r, _| r.mul(IntervalF64::point(s))).lo
            };
            acc = IntervalF64 { lo: bottom.max(0.0), hi: top };
        }
        return if c < 0.0 { Ok(IntervalF64::point(1.0).div(acc)) } else { Ok(acc) };
    }
    if a.lo > 0.0 {
        let (x, y) = (a.lo.powf(c), a.hi.powf(c));
        let mut out = IntervalF64 { lo: x.min(y), hi: x.max(y) };
        for _ in 0..16 { out = IntervalF64::outward(out.lo, out.hi); }
        return Ok(out);
    }
    Err("unsupported fractional power over a non-positive base".into())
}

pub fn eval_interval(expr: &CselExpr, env: &HashMap<String, IntervalF64>) -> Result<IntervalF64, String> {
    eval_interval_with_deadline(expr, env, None)
}

/// `pi` and `e` arrive as their nearest doubles. Neither is exact, so such a literal is the interval between its two
/// neighbouring doubles, which holds the true constant.
fn literal_interval(value: f64) -> IntervalF64 {
    if value.abs() == std::f64::consts::PI || value.abs() == std::f64::consts::E {
        IntervalF64::outward(value, value)
    } else {
        IntervalF64::point(value)
    }
}

pub(crate) fn eval_interval_with_deadline(expr: &CselExpr, env: &HashMap<String, IntervalF64>, deadline: Option<std::time::Instant>) -> Result<IntervalF64, String> {
    if deadline.map_or(false, |d| std::time::Instant::now() >= d) {
        return Err("interval evaluation time budget exhausted".into());
    }
    let result = match expr {
        CselExpr::Literal { value } => literal_interval(*value),
        CselExpr::Symbol { name } => *env.get(name).ok_or_else(|| format!("missing symbol: {name}"))?,
        CselExpr::Unary { op, arg } => {
            let a = eval_interval_with_deadline(arg, env, deadline)?;
            match op.as_str() { "-" | "neg" => IntervalF64 { lo: -a.hi, hi: -a.lo },
                "+" => a, _ => return Err(format!("unsupported unary operator: {op}")) }
        }
        CselExpr::Binary { op, left, right } => {
            let a = eval_interval_with_deadline(left, env, deadline)?;
            let b = eval_interval_with_deadline(right, env, deadline)?;
            match op.as_str() { "+" => a.add(b), "-" => a.sub(b), "*" => a.mul(b),
                "/" => a.div(b),
                "^" => iv_pow_const(a, right)?,
                _ => return Err(format!("unsupported binary operator: {op}")) }
        }
        CselExpr::Call { func, args } if func == "pow" && args.len() == 2 => {
            let a = eval_interval_with_deadline(&args[0], env, deadline)?;
            iv_pow_const(a, &args[1])?
        }
        // Exact interval lattice operations (no rounding: min/max/hull select existing endpoints).
        CselExpr::Call { func, args } if args.len() == 2 && matches!(func.as_str(), "min" | "max" | "hull") => {
            let a = eval_interval_with_deadline(&args[0], env, deadline)?;
            let b = eval_interval_with_deadline(&args[1], env, deadline)?;
            match func.as_str() {
                "min" => IntervalF64 { lo: a.lo.min(b.lo), hi: a.hi.min(b.hi) },
                "max" => IntervalF64 { lo: a.lo.max(b.lo), hi: a.hi.max(b.hi) },
                // Convex hull of two enclosures: the interval form of a Clarke-gradient set for min/max.
                _ => IntervalF64 { lo: a.lo.min(b.lo), hi: a.hi.max(b.hi) },
            }
        }
        CselExpr::Call { func, args } => {
            if args.len() != 1 { return Err("interval functions require one argument".into()); }
            let a = eval_interval_with_deadline(&args[0], env, deadline)?;
            if matches!(func.as_str(), "abs" | "fabs") { return Ok(a.abs()); }  // exact: the lattice range of |x|
            let (lo, hi) = match func.as_str() {
                "exp" => (a.lo.exp(), a.hi.exp()),
                "log" if a.lo > 0.0 => (a.lo.ln(), a.hi.ln()),
                "log10" if a.lo > 0.0 => (a.lo.log10(), a.hi.log10()),
                "sqrt" if a.lo >= 0.0 => (a.lo.sqrt(), a.hi.sqrt()),
                "tanh" => (a.lo.tanh(), a.hi.tanh()),
                "erf" => crate::special::erf_interval(a.lo, a.hi),
                "sinh" => (a.lo.sinh(), a.hi.sinh()),
                "cosh" => {
                    if a.lo <= 0.0 && a.hi >= 0.0 {
                        (1.0, a.lo.cosh().max(a.hi.cosh()))
                    } else {
                        let c1 = a.lo.cosh();
                        let c2 = a.hi.cosh();
                        (c1.min(c2), c1.max(c2))
                    }
                }
                "tan" => {
                    if (a.hi - a.lo) >= 3.14159 {
                        return Err("TAN_POLE_IN_DOMAIN: interval width >= pi".into());
                    }
                    let c_lo = a.lo.cos();
                    let c_hi = a.hi.cos();
                    if c_lo * c_hi <= 0.0 || c_lo.abs() < 1e-12 || c_hi.abs() < 1e-12 {
                        return Err("TAN_POLE_IN_DOMAIN: cos crosses zero".into());
                    }
                    (a.lo.tan(), a.hi.tan())
                }
                // Full codomain avoids platform-dependent argument reduction assumptions.
                "sin" => return Ok(iv_trig(a, true)),
                "cos" => return Ok(iv_trig(a, false)),
                _ => return Err(format!("unsupported function or invalid domain: {func}")),
            };
            // Empirical libm boundary: allow 16 ULP per monotone endpoint.
            let mut out = IntervalF64 { lo, hi };
            for _ in 0..16 { out = IntervalF64::outward(out.lo, out.hi); }
            if func == "erf" || func == "tanh" { out.lo = out.lo.max(-1.0); out.hi = out.hi.min(1.0); } // exact codomain
            out
        }
    };
    Ok(result)
}

#[pyfunction]
pub fn evaluate_interval_f64(expr_json: &str, bounds: HashMap<String, (f64, f64)>) -> PyResult<(f64, f64)> {
    let expr: CselExpr = serde_json::from_str(expr_json).map_err(|e| PyValueError::new_err(e.to_string()))?;
    let mut env = HashMap::new();
    for (name, (lo, hi)) in bounds {
        if lo.is_nan() || hi.is_nan() || lo > hi { return Err(PyValueError::new_err("invalid interval bounds")); }
        env.insert(name, IntervalF64 { lo, hi });
    }
    let out = eval_interval(&expr, &env).map_err(PyValueError::new_err)?;
    Ok((out.lo, out.hi))
}

// ---------------------------------------------------------------------------
// Symbolic Reverse-Mode Adjoint Differentiation over CselExpr
// ---------------------------------------------------------------------------

fn checked_matrix(rows: &[Vec<f64>]) -> Result<DMatrix<f64>, String> {
    let cols = rows.first().ok_or("matrix must not be empty")?.len();
    if cols == 0 || rows.iter().any(|r| r.len() != cols || r.iter().any(|x| !x.is_finite())) {
        return Err("matrix must be finite, rectangular and nonempty".into());
    }
    Ok(DMatrix::from_fn(rows.len(), cols, |i, j| rows[i][j]))
}

fn matrix_rows(m: &DMatrix<f64>) -> Vec<Vec<f64>> {
    (0..m.nrows()).map(|i| (0..m.ncols()).map(|j| m[(i, j)]).collect()).collect()
}

#[derive(Debug, Serialize)]
pub struct IdentifiabilityReport {
    pub singular_values: Vec<f64>,
    pub right_singular_vectors: Vec<Vec<f64>>,
    pub column_norms: Vec<f64>,
    pub dead_parameters: Vec<usize>,
    pub rank: usize,
    pub fim_condition_number: Option<f64>,
    pub brun_gamma_k: Option<f64>,
    pub dimensionless_group_collinearity: bool,
    pub active_coupling: bool,
}

// Two-sided Jacobi diagonalization of the symmetric SVD dilation [0 S; S^T 0].
fn jacobi_svd(s: &DMatrix<f64>) -> Result<(Vec<f64>, DMatrix<f64>), String> {
    let (m, n) = s.shape();
    let size = m + n;
    if size > 256 { return Err("Jacobi dilation dimension exceeds 256".into()); }
    let scale = s.iter().fold(0.0_f64, |a, x| a.max(x.abs()));
    if scale == 0.0 { return Ok((vec![0.0; n], DMatrix::identity(n, n))); }
    let mut a = DMatrix::zeros(size, size);
    for i in 0..m { for j in 0..n { a[(i, m+j)] = s[(i,j)] / scale; a[(m+j,i)] = a[(i,m+j)]; } }
    let mut v = DMatrix::<f64>::identity(size, size);
    let mut converged = false;
    for _ in 0..100 {
        let mut max_off = 0.0_f64;
        for p in 0..size { for q in p+1..size {
            let apq: f64 = a[(p,q)]; max_off = max_off.max(apq.abs());
            if apq.abs() <= 4.0 * f64::EPSILON { continue; }
            let tau: f64 = (a[(q,q)] - a[(p,p)]) / (2.0 * apq);
            let t = if tau == 0.0 { 1.0 } else { tau.signum() / (tau.abs() + tau.hypot(1.0)) };
            let c = 1.0 / (1.0 + t*t).sqrt(); let sn = t*c;
            let app = a[(p,p)]; let aqq = a[(q,q)];
            a[(p,p)] = app - t*apq; a[(q,q)] = aqq + t*apq; a[(p,q)] = 0.0; a[(q,p)] = 0.0;
            for k in 0..size {
                if k != p && k != q {
                    let kp = a[(k,p)]; let kq = a[(k,q)];
                    a[(k,p)] = c*kp - sn*kq; a[(p,k)] = a[(k,p)];
                    a[(k,q)] = sn*kp + c*kq; a[(q,k)] = a[(k,q)];
                }
                let vp = v[(k,p)]; let vq = v[(k,q)];
                v[(k,p)] = c*vp - sn*vq; v[(k,q)] = sn*vp + c*vq;
            }
        } }
        if max_off <= 8.0 * f64::EPSILON { converged = true; break; }
    }
    if !converged { return Err("Jacobi SVD did not converge".into()); }
    let mut order: Vec<_> = (0..size).collect();
    order.sort_by(|&i, &j| a[(j,j)].total_cmp(&a[(i,i)]).then(i.cmp(&j)));
    let cutoff = 64.0 * f64::EPSILON * size as f64;
    let mut sigma = Vec::new(); let mut cols: Vec<nalgebra::DVector<f64>> = Vec::new();
    for &k in &order {
        if a[(k,k)] <= cutoff { continue; }
        let mut col = v.view((m,k), (n,1)).column(0).into_owned();
        let norm = col.norm(); if norm < 0.1 { continue; } col /= norm;
        if let Some(first) = col.iter().find(|x| x.abs() > cutoff) { if *first < 0.0 { col *= -1.0; } }
        sigma.push(a[(k,k)] * scale); cols.push(col);
        if cols.len() == n { break; }
    }
    for &k in &order {
        if cols.len() == n { break; }
        if a[(k,k)].abs() > cutoff { continue; }
        let mut col = v.view((m,k), (n,1)).column(0).into_owned();
        for old in &cols { col -= old * old.dot(&col); }
        let norm = col.norm();
        if norm > cutoff { col /= norm; cols.push(col); sigma.push(0.0); }
    }
    if cols.len() != n || sigma.iter().any(|x| !x.is_finite()) { return Err("SVD basis or range failure".into()); }
    Ok((sigma, DMatrix::from_columns(&cols)))
}

pub fn compute_sensitivity_svd(s_stack: &[Vec<f64>], dead_tol: f64, svd_tol: f64) -> Result<IdentifiabilityReport, String> {
    if !dead_tol.is_finite() || !svd_tol.is_finite() || dead_tol < 0.0 || svd_tol < 0.0 { return Err("invalid SVD tolerances".into()); }
    let s = checked_matrix(s_stack)?;
    let (sigma, v) = jacobi_svd(&s)?;
    let norms: Vec<_> = s.column_iter().map(|c| c.iter().fold(0.0_f64, |a, x| a.hypot(*x))).collect();
    let dead: Vec<_> = norms.iter().enumerate().filter_map(|(j,c)| if *c <= dead_tol { Some(j) } else { None }).collect();
    let rank = sigma.iter().filter(|x| **x > svd_tol * sigma[0].max(f64::MIN_POSITIVE)).count();
    let fim = if rank == s.ncols() { Some((sigma[0] / sigma[sigma.len()-1]).powi(2)).filter(|x| x.is_finite()) } else { None };
    let normalized = DMatrix::from_fn(s.nrows(), s.ncols(), |i,j| if norms[j] > 0.0 { s[(i,j)] / norms[j] } else { 0.0 });
    let (ns, _) = jacobi_svd(&normalized)?;
    let gamma = if rank == s.ncols() { Some(1.0 / ns[ns.len()-1]).filter(|x| x.is_finite()) } else { None };
    Ok(IdentifiabilityReport { singular_values: sigma, right_singular_vectors: matrix_rows(&v), column_norms: norms,
        active_coupling: dead.is_empty(), dimensionless_group_collinearity: dead.is_empty() && rank < s.ncols(),
        dead_parameters: dead, rank, fim_condition_number: fim, brun_gamma_k: gamma })
}

#[derive(Debug, Serialize)]
pub struct EquilibriumSensitivityReport { pub dx_dtheta: Vec<Vec<f64>>, pub dy_dtheta: Vec<Vec<f64>>, pub residual_norm: f64 }

pub fn compute_ift_equilibrium_sensitivity(jx: &[Vec<f64>], jth: &[Vec<f64>], dy_dx: &[Vec<f64>], dy_dth: &[Vec<f64>])
    -> Result<EquilibriumSensitivityReport, String> {
    let x = checked_matrix(jx)?; let t = checked_matrix(jth)?;
    let yx = checked_matrix(dy_dx)?; let yt = checked_matrix(dy_dth)?;
    if !x.is_square() || t.nrows() != x.nrows() || yx.ncols() != x.ncols() || yt.shape() != (yx.nrows(), t.ncols()) {
        return Err("IFT matrix dimension mismatch".into());
    }
    let dx = x.clone().lu().solve(&(-&t)).ok_or("singular equilibrium Jacobian")?;
    let residual = (&x * &dx + &t).norm();
    let dy = yx * &dx + yt;
    if dx.iter().chain(dy.iter()).any(|x| !x.is_finite()) { return Err("nonfinite IFT solution".into()); }
    Ok(EquilibriumSensitivityReport { dx_dtheta: matrix_rows(&dx), dy_dtheta: matrix_rows(&dy), residual_norm: residual })
}

fn lit(v: f64) -> CselExpr {
    CselExpr::Literal { value: v }
}

fn binary(op: &str, a: CselExpr, b: CselExpr) -> CselExpr {
    CselExpr::Binary { op: op.into(), left: Box::new(a), right: Box::new(b) }
}

/// Mathematical (not totalized/clamped) CSEL fragment used by certificates.
pub fn certificate_derivative(expr: &CselExpr, var: &str) -> Result<CselExpr, String> {
    certificate_derivative_with_deadline(expr,var,None)
}

fn certificate_derivative_with_deadline(expr: &CselExpr, var: &str, deadline: Option<std::time::Instant>) -> Result<CselExpr,String> {
    if deadline.map_or(false,|d| std::time::Instant::now()>=d) { return Err("certificate derivative time budget exhausted".into()); }
    let derivative=|e: &CselExpr| certificate_derivative_with_deadline(e,var,deadline);
    Ok(match expr {
        CselExpr::Literal { .. } => lit(0.0),
        CselExpr::Symbol { name } => lit(if name == var { 1.0 } else { 0.0 }),
        CselExpr::Unary { op, arg } if op == "-" || op == "neg" => neg(derivative(arg)?),
        CselExpr::Unary { op, arg } if op == "+" => derivative(arg)?,
        CselExpr::Binary { op, left, right } => {
            let da = derivative(left)?; let db = derivative(right)?;
            match op.as_str() {
                "+" => add(da,db), "-" => sub(da,db),
                "*" => add(mul(da,*right.clone()),mul(*left.clone(),db)),
                "/" => binary("/",sub(mul(da,*right.clone()),mul(*left.clone(),db)),mul(*right.clone(),*right.clone())),
                "^" => power_rule(left, right, da)?,
                _ => return Err(format!("unsupported certificate operator: {op}")),
            }
        }
        CselExpr::Call { func, args } if func == "pow" && args.len() == 2 => {
            let da = derivative(&args[0])?;
            power_rule(&args[0], &args[1], da)?
        }
        // Lipschitz (non-smooth) lattice operators: by Lebourg's mean value theorem every Clarke gradient of
        // min(a, b) / max(a, b) lies in the convex hull of the gradients of a and b, which is what `hull` encloses.
        CselExpr::Call { func, args } if args.len() == 2 && (func == "min" || func == "max") => {
            call2("hull", derivative(&args[0])?, derivative(&args[1])?)
        }
        // |g| is Lipschitz with a kink where g = 0: every Clarke gradient of |g| is +g' (g > 0), -g' (g < 0) or lies between
        // them (g = 0), so by Lebourg's mean value theorem it is inside hull(g', -g'). Sound across the zero crossing.
        CselExpr::Call { func, args } if args.len() == 1 && (func == "abs" || func == "fabs") => {
            let da = derivative(&args[0])?;
            call2("hull", da.clone(), neg(da))
        }
        CselExpr::Call { func, args } if args.len() == 1 => {
            let a = args[0].clone(); let da = derivative(&a)?;
            let factor = match func.as_str() {
                "exp" => call1("exp",a), "log" => binary("/",lit(1.0),a),
                "sqrt" => binary("/",lit(1.0),mul(lit(2.0),call1("sqrt",a))),
                "sin" => call1("cos",a), "cos" => neg(call1("sin",a)),
                "tanh" => { let t = call1("tanh",a); sub(lit(1.0), mul(t.clone(), t)) }
                "sinh" => call1("cosh", a),
                "cosh" => call1("sinh", a),
                // d/dx erf(x) = 2/sqrt(pi) * exp(-x^2), exact (no approximation of erf).
                "erf" => mul(lit(std::f64::consts::FRAC_2_SQRT_PI), call1("exp", neg(mul(a.clone(), a)))),
                _ => return Err(format!("unsupported certificate function: {func}")),
            };
            mul(factor,da)
        }
        _ => return Err("unsupported certificate expression".into()),
    })
}

fn parse_certificate_system(exprs: &[String], n: usize) -> Result<(Vec<CselExpr>, Vec<String>, Vec<Vec<CselExpr>>), String> {
    let (exprs,symbols)=parse_certificate_expressions(exprs,n)?;
    let derivatives=certificate_jacobian_with_deadline(&exprs,&symbols,None)?;
    Ok((exprs,symbols,derivatives))
}

pub(crate) fn parse_certificate_expressions(exprs: &[String], n: usize) -> Result<(Vec<CselExpr>,Vec<String>),String> {
    let exprs: Vec<CselExpr> = exprs.iter().map(|e| serde_json::from_str(e).map_err(|e| e.to_string())).collect::<Result<_,_>>()?;
    let mut symbols = std::collections::BTreeSet::new();
    for expr in &exprs {
        let mut found = HashMap::new(); expr.collect_symbols(&mut found);
        symbols.extend(found.into_keys());
    }
    let mut symbols: Vec<_> = symbols.into_iter().collect();
    if symbols.len() != n {
        if symbols.iter().all(|s| s.strip_prefix('x').and_then(|i| i.parse::<usize>().ok()).map_or(false,|i| i < n)) {
            symbols = (0..n).map(|i| format!("x{i}")).collect();
        } else { return Err("box/center dimension must equal the number of symbols (lexicographic order)".into()); }
    }
    Ok((exprs,symbols))
}

/// d/dx a^c = c * a^(c-1) * a' for a literal exponent c (integer or rational); anything else fails closed.
fn power_rule(base: &CselExpr, exponent: &CselExpr, da: CselExpr) -> Result<CselExpr, String> {
    let c = const_value(exponent).ok_or_else(|| String::from("unsupported certificate exponent: only constant exponents are differentiable"))?;
    let reduced = if c == 2.0 { base.clone() } else if c == 1.0 { lit(1.0) } else {
        CselExpr::Binary { op: "^".into(), left: Box::new(base.clone()), right: Box::new(lit(c - 1.0)) }
    };
    Ok(mul(mul(lit(c), reduced), da))
}

pub(crate) fn certificate_jacobian_with_deadline(exprs: &[CselExpr], symbols: &[String], deadline: Option<std::time::Instant>) -> Result<Vec<Vec<CselExpr>>,String> {
    if deadline.map_or(false,|d| std::time::Instant::now()>=d) { return Err("certificate derivative time budget exhausted".into()); }
    let derivatives=exprs.iter().map(|e| symbols.iter().map(|s| certificate_derivative_with_deadline(e,s,deadline)).collect()).collect::<Result<_,_>>()?;
    if deadline.map_or(false,|d| std::time::Instant::now()>=d) { return Err("certificate derivative time budget exhausted".into()); }
    Ok(derivatives)
}

#[cfg(test)]
mod deadline_tests {
    use super::*;

    #[test]
    fn derivative_construction_observes_deadline_and_preserves_unbounded_api() {
        let expression=mul(CselExpr::Symbol {name:"x0".into()},CselExpr::Symbol {name:"x0".into()});
        let symbols=vec!["x0".into()];
        let expired=Some(std::time::Instant::now());
        assert!(certificate_jacobian_with_deadline(&[expression.clone()],&symbols,expired).unwrap_err().contains("time budget"));
        assert!(certificate_derivative_with_deadline(&expression,"x0",expired).is_err());
        let derivative=certificate_jacobian_with_deadline(&[expression],&symbols,None).unwrap();
        assert_eq!(derivative[0][0].eval(&HashMap::from([("x0".into(),3.0)])),6.0);
        assert!(certificate_jacobian_with_deadline(&[],&[],None).unwrap().is_empty());
    }
}

pub(crate) fn interval_env(symbols: &[String], box_iv: &[IntervalF64]) -> HashMap<String, IntervalF64> {
    symbols.iter().cloned().zip(box_iv.iter().copied()).collect()
}

fn interval_jacobian(derivatives: &[Vec<CselExpr>], env: &HashMap<String, IntervalF64>) -> Result<Vec<Vec<IntervalF64>>, String> {
    derivatives.iter().map(|row| row.iter().map(|e| eval_interval(e,env)).collect()).collect()
}

#[derive(Debug, Serialize)]
pub struct KrawczykCertificate {
    pub certified: bool,
    pub excluded: bool,
    pub symbols: Vec<String>,
    pub box_z: Vec<IntervalF64>,
    pub krawczyk_box: Vec<IntervalF64>,
    pub interval_jacobian: Vec<Vec<IntervalF64>>,
    pub krawczyk_jacobian: Option<Vec<Vec<IntervalF64>>>,
}

pub fn certify_krawczyk_fixed_point(exprs: &[String], z_center: &[f64], rad: f64) -> Result<KrawczykCertificate, String> {
    let n = z_center.len();
    if n == 0 || n > 32 || exprs.len() != n || !rad.is_finite() || rad <= 0.0 || z_center.iter().any(|x| !x.is_finite()) {
        return Err("invalid Krawczyk dimensions, center or radius".into());
    }
    let (exprs,symbols,derivatives) = parse_certificate_system(exprs,n)?;
    let z: Vec<_> = z_center.iter().map(|x| IntervalF64::outward(x-rad,x+rad)).collect();
    let points: Vec<_> = z_center.iter().map(|x| IntervalF64::point(*x)).collect();
    let env = interval_env(&symbols,&z); let center_env = interval_env(&symbols,&points);
    let jac = interval_jacobian(&derivatives,&env)?;
    let center_jac = interval_jacobian(&derivatives,&center_env)?;
    let midpoint = DMatrix::from_fn(n,n,|i,j| 0.5*center_jac[i][j].lo + 0.5*center_jac[i][j].hi);
    let c = midpoint.try_inverse().ok_or("singular Krawczyk preconditioner")?;
    if c.iter().any(|x| !x.is_finite()) { return Err("nonfinite Krawczyk preconditioner".into()); }
    let g = exprs.iter().map(|e| eval_interval(e,&center_env)).collect::<Result<Vec<_>,_>>()?;
    let mut kbox = Vec::new();
    for i in 0..n {
        let mut base = points[i];
        for j in 0..n { base = base.sub(IntervalF64::point(c[(i,j)]).mul(g[j])); }
        for j in 0..n {
            let mut r = IntervalF64::point(if i == j { 1.0 } else { 0.0 });
            for l in 0..n { r = r.sub(IntervalF64::point(c[(i,l)]).mul(jac[l][j])); }
            base = base.add(r.mul(z[j].sub(points[j])));
        }
        kbox.push(base);
    }
    let certified = kbox.iter().zip(&z).all(|(k,z)| k.lo > z.lo && k.hi < z.hi);
    let excluded = kbox.iter().zip(&z).any(|(k,z)| k.hi < z.lo || k.lo > z.hi);
    let kj = if certified { Some(interval_jacobian(&derivatives,&interval_env(&symbols,&kbox))?) } else { None };
    Ok(KrawczykCertificate { certified, excluded, symbols, box_z: z, krawczyk_box: kbox,
        interval_jacobian: jac, krawczyk_jacobian: kj })
}

#[derive(Debug, Serialize)]
pub struct ExhaustiveRefutationResult {
    pub refuted: bool,
    pub budget_exhausted: bool,
    pub certified_refuted_volume_fraction: f64,
    pub boxes_evaluated: usize,
    pub certified_subbox_count: usize,
    pub max_unresolved_upper_bound: Option<f64>,
    pub unresolved_bound_unbounded: bool,
    pub effective_max_boxes: usize,
    pub symbols: Vec<String>,
}

pub fn dimension_scaled_box_budget(n: usize) -> usize {
    2048usize.saturating_mul(1usize << n.saturating_sub(3).min(4)).min(32768)
}

#[derive(Debug, Serialize)]
pub struct StabilityCertificate {
    pub certified: bool,
    pub method: String,
    pub hurwitz_determinants: Vec<IntervalF64>,
    pub reason: Option<String>,
    pub bauer_fike: Option<BauerFikeBound>,
}

#[derive(Debug, Serialize)]
pub struct BauerFikeBound {
    pub eigenvector_condition_upper: f64,
    pub radius_norm_upper: f64,
    pub eigenpair_residual_upper: f64,
    pub spectral_abscissa_upper: f64,
}

#[derive(Clone, Copy)]
struct ComplexInterval { re: IntervalF64, im: IntervalF64 }

impl ComplexInterval {
    fn point(z: nalgebra::Complex<f64>) -> Self { Self { re: IntervalF64::point(z.re), im: IntervalF64::point(z.im) } }
    fn add(self, b: Self) -> Self { Self { re: self.re.add(b.re), im: self.im.add(b.im) } }
    fn sub(self, b: Self) -> Self { Self { re: self.re.sub(b.re), im: self.im.sub(b.im) } }
    fn mul(self, b: Self) -> Self {
        Self { re: self.re.mul(b.re).sub(self.im.mul(b.im)), im: self.re.mul(b.im).add(self.im.mul(b.re)) }
    }
    fn abs_squared_upper(self) -> f64 {
        let a=self.re.lo.abs().max(self.re.hi.abs()); let b=self.im.lo.abs().max(self.im.hi.abs());
        next_up_compat(next_up_compat(a*a)+next_up_compat(b*b))
    }
}

fn frobenius_upper(values: impl Iterator<Item=ComplexInterval>) -> f64 {
    next_up_compat(values.fold(0.0,|sum,z| next_up_compat(sum+z.abs_squared_upper())).sqrt())
}

fn bauer_fike_bound(j: &[Vec<IntervalF64>]) -> Result<BauerFikeBound,String> {
    use nalgebra::{Complex, linalg::Schur};
    let n=j.len(); let zero=Complex::new(0.0,0.0);
    let midpoint=DMatrix::from_fn(n,n,|i,k| Complex::new(0.5*j[i][k].lo+0.5*j[i][k].hi,0.0));
    let (q,t)=Schur::try_new(midpoint.clone(),f64::EPSILON,10000).ok_or("midpoint Schur decomposition did not converge")?.unpack();
    let lambda=t.diagonal();
    let mut u=DMatrix::from_element(n,n,zero);
    for k in 0..n {
        u[(k,k)]=Complex::new(1.0,0.0);
        for i in (0..k).rev() {
            let rhs=(i+1..=k).fold(zero,|sum,l| sum+t[(i,l)]*u[(l,k)]);
            let divisor=t[(i,i)]-lambda[k];
            if divisor.norm() <= 64.0*f64::EPSILON*(1.0+lambda[k].norm()) {
                if rhs.norm() > 64.0*f64::EPSILON { return Err("midpoint is defective or eigenvectors are unresolved".into()); }
                u[(i,k)]=zero;
            } else { u[(i,k)]=-rhs/divisor; }
        }
        let norm=u.column(k).norm();
        if !norm.is_finite() || norm==0.0 { return Err("nonfinite eigenvector".into()); }
        for i in 0..n { u[(i,k)]/=Complex::new(norm,0.0); }
    }
    let v=q*u;
    let b=v.clone().try_inverse().ok_or("singular midpoint eigenbasis")?;
    if v.iter().chain(b.iter()).chain(lambda.iter()).any(|z| !z.re.is_finite() || !z.im.is_finite()) { return Err("nonfinite eigenbasis".into()); }
    let point=ComplexInterval::point;
    let mut inverse_residual=Vec::new(); let mut eigenpair_residual=Vec::new(); let mut radii=Vec::new();
    for i in 0..n { for k in 0..n {
        let mut bv=point(zero); let mut av=point(zero);
        for l in 0..n {
            bv=bv.add(point(b[(i,l)]).mul(point(v[(l,k)])));
            av=av.add(point(midpoint[(i,l)]).mul(point(v[(l,k)])));
        }
        inverse_residual.push(point(Complex::new(if i==k {1.0} else {0.0},0.0)).sub(bv));
        eigenpair_residual.push(av.sub(point(v[(i,k)]).mul(point(lambda[k]))));
        let mid=midpoint[(i,k)].re;
        let radius=next_up_compat((j[i][k].hi-mid).max(mid-j[i][k].lo));
        radii.push(point(Complex::new(radius,0.0)));
    } }
    // The Neumann bound verifies invertibility of the *computed* basis. The
    // eigenpair residual also covers all eigensolver and Schur rounding errors.
    let eta=frobenius_upper(inverse_residual.into_iter());
    if eta>=1.0 { return Err("eigenbasis inverse could not be verified".into()); }
    let inv_norm=next_up_compat(frobenius_upper(b.iter().copied().map(point))/next_down_compat(1.0-eta));
    let v_norm=frobenius_upper(v.iter().copied().map(point));
    let condition=next_up_compat(inv_norm*v_norm);
    if !condition.is_finite() || condition>1e10 { return Err("midpoint eigenbasis is ill-conditioned".into()); }
    let radius=frobenius_upper(radii.into_iter()); let residual=frobenius_upper(eigenpair_residual.into_iter());
    let perturbation=next_up_compat(inv_norm*next_up_compat(residual+next_up_compat(radius*v_norm)));
    let max_real=lambda.iter().map(|z| z.re).fold(f64::NEG_INFINITY,f64::max);
    let upper=next_up_compat(max_real+perturbation);
    if !upper.is_finite() { return Err("Bauer-Fike bound overflow".into()); }
    Ok(BauerFikeBound { eigenvector_condition_upper:condition, radius_norm_upper:radius,
        eigenpair_residual_upper:residual,spectral_abscissa_upper:upper })
}

fn interval_determinant(a: &[Vec<IntervalF64>]) -> IntervalF64 {
    if a.is_empty() { return IntervalF64::point(1.0); }
    let mut det = IntervalF64::point(0.0);
    for j in 0..a.len() {
        let minor: Vec<Vec<_>> = a.iter().skip(1).map(|r| r.iter().enumerate().filter_map(|(k,x)| if k != j { Some(*x) } else { None }).collect()).collect();
        let term = a[0][j].mul(interval_determinant(&minor));
        det = if j % 2 == 0 { det.add(term) } else { det.sub(term) };
    }
    det
}

pub fn certify_interval_stability(j_iv: &[Vec<IntervalF64>]) -> Result<StabilityCertificate,String> {
    let n = j_iv.len();
    if n == 0 || n > 64 || j_iv.iter().any(|r| r.len() != n || r.iter().any(|x| !x.lo.is_finite() || !x.hi.is_finite() || x.lo > x.hi)) {
        return Err("stability requires a finite square interval matrix of order 1..64".into());
    }
    if n > 4 {
        let stable = (0..n).all(|i| {
            let mut bound = j_iv[i][i].hi;
            for j in 0..n { if i != j { bound = next_up_compat(bound + j_iv[i][j].lo.abs().max(j_iv[i][j].hi.abs())); } }
            bound < 0.0
        });
        let bound=bauer_fike_bound(j_iv);
        let bf_stable=bound.as_ref().map_or(false,|b| b.spectral_abscissa_upper<0.0);
        let reason=match &bound { Err(e) if !stable => Some(e.clone()), Ok(_) if !stable && !bf_stable => Some("Bauer-Fike and Gershgorin bounds are inconclusive".into()), _ => None };
        return Ok(StabilityCertificate { certified:stable || bf_stable,
            method:if bf_stable { "INTERVAL_BAUER_FIKE".into() } else { "INTERVAL_GERSHGORIN".into() },
            hurwitz_determinants:Vec::new(), reason, bauer_fike:bound.ok() });
    }
    let mut coeff = vec![IntervalF64::point(1.0)];
    for k in 1..=n {
        let mut sum = IntervalF64::point(0.0);
        for mask in 1usize..1usize<<n {
            if mask.count_ones() as usize != k { continue; }
            let ids: Vec<_> = (0..n).filter(|i| mask & (1<<i) != 0).collect();
            let minor: Vec<Vec<_>> = ids.iter().map(|&i| ids.iter().map(|&j| j_iv[i][j]).collect()).collect();
            sum = sum.add(interval_determinant(&minor));
        }
        if k % 2 == 1 { sum = IntervalF64 { lo: -sum.hi, hi: -sum.lo }; }
        coeff.push(sum);
    }
    let h: Vec<Vec<_>> = (0..n).map(|i| (0..n).map(|j| {
        let k = 2*j as isize - i as isize + 1;
        if k >= 0 && k <= n as isize { coeff[k as usize] } else { IntervalF64::point(0.0) }
    }).collect()).collect();
    let determinants: Vec<_> = (1..=n).map(|k| interval_determinant(&h[..k].iter().map(|r| r[..k].to_vec()).collect::<Vec<_>>())).collect();
    let certified = determinants.iter().all(|d| d.lo > 0.0);
    Ok(StabilityCertificate { certified, method: "INTERVAL_ROUTH_HURWITZ".into(), hurwitz_determinants: determinants,
        reason: if certified { None } else { Some("Hurwitz determinant not strictly positive".into()) }, bauer_fike:None })
}

/// Cooperative 1500 ms total-call budget, including symbolic differentiation.
/// Parsing (<=64 KiB, serde's depth bound), individual AST clones/allocations,
/// result cleanup/serialization and OS scheduling cannot be preempted. A hard
/// real-time bound requires an external worker/process deadline.
pub fn branch_and_bound_refute(margin_expr: &str, box_lo: &[f64], box_hi: &[f64], eps_total: f64, max_boxes: usize)
    -> Result<ExhaustiveRefutationResult, String> {
    branch_and_bound_refute_budget(margin_expr, box_lo, box_hi, eps_total, max_boxes, 1500)
}

/// Same search with an explicit wall-clock guard (1..=60000 ms). The box count (`max_boxes`) stays the deterministic work
/// cap; the guard only bounds a hang, and exhausting it is reported as `budget_exhausted` (never as a refutation).
pub fn branch_and_bound_refute_budget(margin_expr: &str, box_lo: &[f64], box_hi: &[f64], eps_total: f64, max_boxes: usize, budget_ms: u64)
    -> Result<ExhaustiveRefutationResult, String> {
    if !(1..=60_000).contains(&budget_ms) { return Err("refutation time budget must be 1..=60000 ms".into()); }
    let start = std::time::Instant::now();
    let deadline = start + std::time::Duration::from_millis(budget_ms);
    let n = box_lo.len();
    if n == 0 || n > 64 || margin_expr.len() > 65536 || box_hi.len() != n || !eps_total.is_finite() || eps_total < 0.0
        || box_lo.iter().zip(box_hi).any(|(l,h)| !l.is_finite() || !h.is_finite() || l > h) {
        return Err("invalid refutation box or uncertainty".into());
    }
    let limit = max_boxes.min(dimension_scaled_box_budget(n));
    let (exprs,symbols)=parse_certificate_expressions(&[margin_expr.into()],n)?;
    let derivatives=certificate_jacobian_with_deadline(&exprs,&symbols,Some(deadline));
    let derivatives=match derivatives {
        Ok(d) if std::time::Instant::now()<deadline => d,
        Err(e) if std::time::Instant::now()<deadline => return Err(e),
        _ => return Ok(ExhaustiveRefutationResult { refuted:false,budget_exhausted:true,
            certified_refuted_volume_fraction:0.0,boxes_evaluated:0,certified_subbox_count:0,
            max_unresolved_upper_bound:None,unresolved_bound_unbounded:true,effective_max_boxes:limit,symbols }),
    };
    let root: Vec<_> = box_lo.iter().zip(box_hi).map(|(l,h)| IntervalF64 { lo: *l, hi: *h }).collect();
    let mut queue = vec![(root,1.0_f64,f64::INFINITY)]; let mut unresolved = Vec::new();
    let mut evaluated = 0; let mut certified_count = 0; let mut volume = 0.0_f64;
    while !queue.is_empty() && evaluated < limit && start.elapsed().as_millis() < u128::from(budget_ms) {
        let (box_iv,weight,inherited_upper) = queue.pop().unwrap();
        let env = interval_env(&symbols,&box_iv);
        let mid: Vec<_> = box_iv.iter().map(|iv| IntervalF64::point(0.5*iv.lo + 0.5*iv.hi)).collect();
        let bound = || -> Result<f64,String> {
            let natural = eval_interval_with_deadline(&exprs[0],&env,Some(deadline))?;
            let mut centered = eval_interval_with_deadline(&exprs[0],&interval_env(&symbols,&mid),Some(deadline))?;
            for j in 0..n { centered = centered.add(eval_interval_with_deadline(&derivatives[0][j],&env,Some(deadline))?.mul(box_iv[j].sub(mid[j]))); }
            Ok(natural.hi.min(centered.hi).min(inherited_upper))
        };
        let upper = match bound() {
            Ok(upper) => upper,
            Err(_) if std::time::Instant::now() >= deadline => { queue.push((box_iv,weight,inherited_upper)); break; }
            Err(error) => return Err(error),
        };
        evaluated += 1;
        if next_up_compat(upper + eps_total) < 0.0 {
            certified_count += 1; volume = next_down_compat(volume + weight).max(0.0); continue;
        }
        let split = (0..n).max_by(|&i,&j| (box_iv[i].hi-box_iv[i].lo).total_cmp(&(box_iv[j].hi-box_iv[j].lo)).then(j.cmp(&i))).unwrap();
        let center = mid[split].lo;
        if center <= box_iv[split].lo || center >= box_iv[split].hi { unresolved.push(upper); continue; }
        let width = IntervalF64::point(box_iv[split].hi).sub(IntervalF64::point(box_iv[split].lo));
        let left_width = IntervalF64::point(center).sub(IntervalF64::point(box_iv[split].lo));
        let right_width = IntervalF64::point(box_iv[split].hi).sub(IntervalF64::point(center));
        let left_weight = next_down_compat(weight * left_width.div(width).lo).max(0.0);
        let right_weight = next_down_compat(weight * right_width.div(width).lo).max(0.0);
        let mut left = box_iv.clone(); let mut right = box_iv;
        left[split].hi = center; right[split].lo = center;
        queue.push((right,right_weight,upper)); queue.push((left,left_weight,upper));
    }
    let exhausted = !queue.is_empty();
    unresolved.extend(queue.into_iter().map(|(_,_,bound)| bound));
    let max_upper = unresolved.into_iter().reduce(f64::max);
    let refuted = max_upper.is_none();
    let unbounded = max_upper.map_or(false, |x| !x.is_finite());
    Ok(ExhaustiveRefutationResult { refuted, budget_exhausted: exhausted,
        certified_refuted_volume_fraction: if refuted { 1.0 } else { volume.min(1.0) }, boxes_evaluated: evaluated,
        certified_subbox_count: certified_count, max_unresolved_upper_bound: max_upper.filter(|x| x.is_finite()),
        unresolved_bound_unbounded: unbounded,
        effective_max_boxes: limit, symbols })
}

fn add(a: CselExpr, b: CselExpr) -> CselExpr {
    match (&a, &b) {
        (CselExpr::Literal { value: 0.0 }, _) => b,
        (_, CselExpr::Literal { value: 0.0 }) => a,
        (CselExpr::Literal { value: x }, CselExpr::Literal { value: y }) => lit(x + y),
        _ => CselExpr::Binary {
            op: "+".into(),
            left: Box::new(a),
            right: Box::new(b),
        },
    }
}

fn sub(a: CselExpr, b: CselExpr) -> CselExpr {
    match (&a, &b) {
        (_, CselExpr::Literal { value: 0.0 }) => a,
        (CselExpr::Literal { value: 0.0 }, _) => neg(b),
        (CselExpr::Literal { value: x }, CselExpr::Literal { value: y }) => lit(x - y),
        _ => CselExpr::Binary {
            op: "-".into(),
            left: Box::new(a),
            right: Box::new(b),
        },
    }
}

fn mul(a: CselExpr, b: CselExpr) -> CselExpr {
    match (&a, &b) {
        (CselExpr::Literal { value: 0.0 }, _) | (_, CselExpr::Literal { value: 0.0 }) => lit(0.0),
        (CselExpr::Literal { value: 1.0 }, _) => b,
        (_, CselExpr::Literal { value: 1.0 }) => a,
        (CselExpr::Literal { value: x }, CselExpr::Literal { value: y }) => lit(x * y),
        _ => CselExpr::Binary {
            op: "*".into(),
            left: Box::new(a),
            right: Box::new(b),
        },
    }
}

fn neg(a: CselExpr) -> CselExpr {
    match a {
        CselExpr::Literal { value: 0.0 } => lit(0.0),
        CselExpr::Literal { value: v } => lit(-v),
        CselExpr::Unary { op, arg } if op == "-" || op == "neg" => *arg,
        other => CselExpr::Unary {
            op: "-".into(),
            arg: Box::new(other),
        },
    }
}

fn sdiv(a: CselExpr, b: CselExpr) -> CselExpr {
    match (&a, &b) {
        (CselExpr::Literal { value: 0.0 }, _) => lit(0.0),
        (_, CselExpr::Literal { value: 1.0 }) => a,
        _ => CselExpr::Call {
            func: "safe_div".into(),
            args: vec![a, b],
        },
    }
}

fn call2(func: &str, a: CselExpr, b: CselExpr) -> CselExpr {
    CselExpr::Call { func: func.into(), args: vec![a, b] }
}

fn call1(func: &str, a: CselExpr) -> CselExpr {
    CselExpr::Call {
        func: func.into(),
        args: vec![a],
    }
}

/// Reverse-mode adjoint accumulation on a CselExpr:
/// Propagates `adjoint` from the output port backward to every `Symbol` input port,
/// naturally summing contributions across `!` promotion (duplication) sites.
pub fn reverse_adjoint(
    expr: &CselExpr,
    adjoint: CselExpr,
    grads: &mut HashMap<String, CselExpr>,
) -> Result<(), String> {
    if matches!(adjoint, CselExpr::Literal { value: 0.0 }) {
        return Ok(());
    }
    match expr {
        CselExpr::Literal { .. } => Ok(()),
        CselExpr::Symbol { name } => {
            let entry = grads.entry(name.clone()).or_insert_with(|| lit(0.0));
            let prev = entry.clone();
            *entry = add(prev, adjoint);
            Ok(())
        }
        CselExpr::Unary { op, arg } => {
            let next_adj = match op.as_str() {
                "-" | "neg" => neg(adjoint),
                _ => adjoint,
            };
            reverse_adjoint(arg, next_adj, grads)
        }
        CselExpr::Binary { op, left, right } => match op.as_str() {
            "+" => {
                reverse_adjoint(left, adjoint.clone(), grads)?;
                reverse_adjoint(right, adjoint, grads)
            }
            "-" => {
                reverse_adjoint(left, adjoint.clone(), grads)?;
                reverse_adjoint(right, neg(adjoint), grads)
            }
            "*" => {
                reverse_adjoint(left, mul(adjoint.clone(), *right.clone()), grads)?;
                reverse_adjoint(right, mul(adjoint, *left.clone()), grads)
            }
            "/" => {
                // d/dl (l / r) = 1 / r ; d/dr (l / r) = -l / r^2
                let dl = sdiv(adjoint.clone(), *right.clone());
                let r2 = mul(*right.clone(), *right.clone());
                let dr = neg(sdiv(mul(adjoint, *left.clone()), r2));
                reverse_adjoint(left, dl, grads)?;
                reverse_adjoint(right, dr, grads)
            }
            "^" | "**" => {
                if let Some(p) = const_value(right) {
                    let pow_m1 = CselExpr::Call {
                        func: "safe_pow".into(),
                        args: vec![*left.clone(), lit(p - 1.0)],
                    };
                    let dl = mul(adjoint, mul(lit(p), pow_m1));
                    reverse_adjoint(left, dl, grads)
                } else {
                    // d/dl (l^r) = r * l^(r-1)
                    let pow_m1 = CselExpr::Call {
                        func: "safe_pow".into(),
                        args: vec![*left.clone(), sub(*right.clone(), lit(1.0))],
                    };
                    let dl = mul(adjoint.clone(), mul(*right.clone(), pow_m1));
                    let full = CselExpr::Call {
                        func: "safe_pow".into(),
                        args: vec![*left.clone(), *right.clone()],
                    };
                    let dr = mul(adjoint, mul(full, call1("safe_log", call1("abs", *left.clone()))));
                    reverse_adjoint(left, dl, grads)?;
                    reverse_adjoint(right, dr, grads)
                }
            }
            _ => Err(format!("ADJOINT_UNSUPPORTED_OPERATOR: {}", op)),
        },
        CselExpr::Call { func, args } => {
            if args.is_empty() {
                return Ok(());
            }
            let a0 = args[0].clone();
            match func.as_str() {
                "safe_div" if args.len() >= 2 => {
                    let a1 = args[1].clone();
                    let dl = sdiv(adjoint.clone(), a1.clone());
                    let dr = neg(sdiv(mul(adjoint, a0), mul(a1.clone(), a1)));
                    reverse_adjoint(&args[0], dl, grads)?;
                    reverse_adjoint(&args[1], dr, grads)
                }
                "safe_exp" | "exp" => {
                    let da = mul(adjoint, call1("safe_exp", a0));
                    reverse_adjoint(&args[0], da, grads)
                }
                "safe_log" | "log" => {
                    let da = sdiv(adjoint, a0);
                    reverse_adjoint(&args[0], da, grads)
                }
                "log1p" => {
                    let da = sdiv(adjoint, add(lit(1.0), a0));
                    reverse_adjoint(&args[0], da, grads)
                }
                "expm1" => {
                    let da = mul(adjoint, call1("safe_exp", a0));
                    reverse_adjoint(&args[0], da, grads)
                }
                "safe_sqrt" | "sqrt" => {
                    let da = sdiv(adjoint, mul(lit(2.0), call1("safe_sqrt", a0)));
                    reverse_adjoint(&args[0], da, grads)
                }
                "safe_sin" | "sin" => {
                    let da = mul(adjoint, call1("safe_cos", a0));
                    reverse_adjoint(&args[0], da, grads)
                }
                "safe_cos" | "cos" => {
                    let da = neg(mul(adjoint, call1("safe_sin", a0)));
                    reverse_adjoint(&args[0], da, grads)
                }
                "erf" => {
                    let da = mul(adjoint, mul(lit(std::f64::consts::FRAC_2_SQRT_PI), call1("exp", neg(mul(a0.clone(), a0)))));
                    reverse_adjoint(&args[0], da, grads)
                }
                "safe_tanh" | "tanh" => {
                    let t = call1("safe_tanh", a0);
                    let da = mul(adjoint, sub(lit(1.0), mul(t.clone(), t)));
                    reverse_adjoint(&args[0], da, grads)
                }
                "log10" => {
                    let da = sdiv(adjoint, mul(a0, lit(std::f64::consts::LN_10)));
                    reverse_adjoint(&args[0], da, grads)
                }
                "safe_tan" | "tan" => {
                    let t = call1("tan", a0);
                    let da = mul(adjoint, add(lit(1.0), mul(t.clone(), t)));
                    reverse_adjoint(&args[0], da, grads)
                }
                "sinh" => {
                    let da = mul(adjoint, call1("cosh", a0));
                    reverse_adjoint(&args[0], da, grads)
                }
                "cosh" => {
                    let da = mul(adjoint, call1("sinh", a0));
                    reverse_adjoint(&args[0], da, grads)
                }
                "safe_pow" | "pow" if args.len() >= 2 => {
                    let bin = CselExpr::Binary {
                        op: "^".into(),
                        left: Box::new(args[0].clone()),
                        right: Box::new(args[1].clone()),
                    };
                    reverse_adjoint(&bin, adjoint, grads)
                }
                "abs" | "fabs" => {
                    let sgn = CselExpr::Call {
                        func: "where".into(),
                        args: vec![a0, lit(1.0), lit(-1.0)],
                    };
                    reverse_adjoint(&args[0], mul(adjoint, sgn), grads)
                }
                "min" if args.len() >= 2 => {
                    let diff = sub(args[0].clone(), args[1].clone());
                    let ga = CselExpr::Call {
                        func: "where".into(),
                        args: vec![diff.clone(), lit(0.0), adjoint.clone()],
                    };
                    let gb = CselExpr::Call {
                        func: "where".into(),
                        args: vec![diff, adjoint, lit(0.0)],
                    };
                    reverse_adjoint(&args[0], ga, grads)?;
                    reverse_adjoint(&args[1], gb, grads)
                }
                "max" if args.len() >= 2 => {
                    let diff = sub(args[1].clone(), args[0].clone());
                    let ga = CselExpr::Call {
                        func: "where".into(),
                        args: vec![diff.clone(), lit(0.0), adjoint.clone()],
                    };
                    let gb = CselExpr::Call {
                        func: "where".into(),
                        args: vec![diff, adjoint, lit(0.0)],
                    };
                    reverse_adjoint(&args[0], ga, grads)?;
                    reverse_adjoint(&args[1], gb, grads)
                }
                "smooth_clamp" if args.len() >= 3 => {
                    // d/dx smooth_clamp(x, a, b) = (b-a) * 10 * sig * (1 - sig)
                    let lo = args[1].clone();
                    let hi = args[2].clone();
                    let mid = mul(lit(0.5), add(lo.clone(), hi.clone()));
                    let sig = sdiv(
                        lit(1.0),
                        add(lit(1.0), call1("safe_exp", mul(lit(-10.0), sub(a0, mid)))),
                    );
                    let deriv = mul(
                        lit(10.0),
                        mul(sub(hi, lo), mul(sig.clone(), sub(lit(1.0), sig))),
                    );
                    reverse_adjoint(&args[0], mul(adjoint, deriv), grads)
                }
                "where" if args.len() >= 3 => {
                    let dt = CselExpr::Call {
                        func: "where".into(),
                        args: vec![a0.clone(), adjoint.clone(), lit(0.0)],
                    };
                    let df = CselExpr::Call {
                        func: "where".into(),
                        args: vec![a0, lit(0.0), adjoint],
                    };
                    reverse_adjoint(&args[1], dt, grads)?;
                    reverse_adjoint(&args[2], df, grads)
                }
                _ => Err(format!("ADJOINT_UNSUPPORTED_FUNCTION: {}", func)),
            }
        }
    }
}

pub fn csel_to_string(expr: &CselExpr) -> String {
    match expr {
        CselExpr::Literal { value } => {
            if (*value - value.round()).abs() < 1e-12 && value.abs() < 1e15 {
                format!("{:.1}", value)
            } else {
                format!("{}", value)
            }
        }
        CselExpr::Symbol { name } => name.clone(),
        CselExpr::Unary { op, arg } => format!("({}{})", op, csel_to_string(arg)),
        CselExpr::Binary { op, left, right } => {
            format!("({} {} {})", csel_to_string(left), op, csel_to_string(right))
        }
        CselExpr::Call { func, args } => {
            let parts: Vec<String> = args.iter().map(csel_to_string).collect();
            format!("{}({})", func, parts.join(", "))
        }
    }
}

// ---------------------------------------------------------------------------
// Jacobian Spectrum & Stiffness Analysis
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct JacobianAnalysisResult {
    pub state_vars: Vec<String>,
    pub jacobian: Vec<Vec<f64>>,
    pub symbolic_jacobian: Vec<Vec<String>>,
    pub eigenvalues: Vec<[f64; 2]>,
    #[serde(default)]
    pub spectrum: Option<Vec<[f64; 2]>>,
    pub spectral_radius: f64,
    pub stiffness_ratio: f64,
    pub recommended_solver: String,
}

fn is_all_zero(jacobian: &[Vec<f64>]) -> bool {
    jacobian.iter().all(|row| row.iter().all(|&v| v == 0.0))
}

fn is_upper_triangular(jacobian: &[Vec<f64>]) -> bool {
    for (r, row) in jacobian.iter().enumerate() {
        for (c, &v) in row.iter().enumerate() {
            if r > c && v != 0.0 {
                return false;
            }
        }
    }
    true
}

fn is_lower_triangular(jacobian: &[Vec<f64>]) -> bool {
    for (r, row) in jacobian.iter().enumerate() {
        for (c, &v) in row.iter().enumerate() {
            if c > r && v != 0.0 {
                return false;
            }
        }
    }
    true
}

fn compute_bounded_eigenvalues(jacobian: &[Vec<f64>]) -> Option<Vec<[f64; 2]>> {
    let n = jacobian.len();
    if n == 0 {
        return Some(vec![]);
    }
    if is_all_zero(jacobian) {
        return Some(vec![[0.0, 0.0]; n]);
    }
    if is_upper_triangular(jacobian) || is_lower_triangular(jacobian) {
        let diag = (0..n)
            .map(|i| {
                let v = jacobian[i][i];
                [if v.is_finite() { v } else { 0.0 }, 0.0]
            })
            .collect();
        return Some(diag);
    }
    let mut flat = Vec::with_capacity(n * n);
    for row in jacobian {
        flat.extend_from_slice(row);
    }
    let mat = DMatrix::from_row_slice(n, n, &flat);
    let schur = nalgebra::Schur::try_new(mat, 1e-12, 500)?;
    let eigs = schur.complex_eigenvalues();
    let mut out = Vec::with_capacity(n);
    for c in eigs.iter() {
        let re = if c.re.is_finite() { c.re } else { 0.0 };
        let im = if c.im.is_finite() { c.im } else { 0.0 };
        out.push([re, im]);
    }
    Some(out)
}

pub fn analyze_jacobian_spectrum(
    state_vars: &[String],
    equations: &[(String, CselExpr)],
    env: &HashMap<String, f64>,
) -> Result<JacobianAnalysisResult, String> {
    analyze_jacobian_spectrum_opts(state_vars, equations, env, true)
}

pub fn analyze_jacobian_spectrum_opts(
    state_vars: &[String],
    equations: &[(String, CselExpr)],
    env: &HashMap<String, f64>,
    compute_spectrum: bool,
) -> Result<JacobianAnalysisResult, String> {
    let n = state_vars.len();
    let mut jacobian = vec![vec![0.0; n]; n];
    let mut symbolic_jacobian = vec![vec!["0.0".to_string(); n]; n];

    for (row, (_, expr)) in equations.iter().enumerate() {
        if row >= n {
            break;
        }
        let mut grads: HashMap<String, CselExpr> = HashMap::new();
        reverse_adjoint(expr, lit(1.0), &mut grads)?;
        for (col, var) in state_vars.iter().enumerate() {
            if let Some(g) = grads.get(var) {
                symbolic_jacobian[row][col] = csel_to_string(g);
                let val = g.eval(env);
                jacobian[row][col] = if val.is_finite() { val } else { 0.0 };
            }
        }
    }

    if n == 0 || !compute_spectrum {
        return Ok(JacobianAnalysisResult {
            state_vars: state_vars.to_vec(),
            jacobian,
            symbolic_jacobian,
            eigenvalues: vec![],
            spectrum: None,
            spectral_radius: 0.0,
            stiffness_ratio: 1.0,
            recommended_solver: "rk4".into(),
        });
    }

    let spectrum = compute_bounded_eigenvalues(&jacobian);
    let eigenvalues = match &spectrum {
        Some(eigs) => eigs.clone(),
        None => {
            return Ok(JacobianAnalysisResult {
                state_vars: state_vars.to_vec(),
                jacobian,
                symbolic_jacobian,
                eigenvalues: vec![],
                spectrum: None,
                spectral_radius: 0.0,
                stiffness_ratio: 1.0,
                recommended_solver: "rk4".into(),
            });
        }
    };

    let mut spectral_radius = 0.0_f64;
    let mut max_re = 0.0_f64;
    let mut min_nonzero_re = f64::INFINITY;

    for &[re, im] in &eigenvalues {
        let mag = (re * re + im * im).sqrt();
        if mag > spectral_radius {
            spectral_radius = mag;
        }
        let abs_re = re.abs();
        if abs_re > max_re {
            max_re = abs_re;
        }
        if abs_re > 1e-12 && abs_re < min_nonzero_re {
            min_nonzero_re = abs_re;
        }
    }

    let stiffness_ratio = if min_nonzero_re.is_finite() && min_nonzero_re > 0.0 {
        (max_re / min_nonzero_re).max(1.0)
    } else if spectral_radius > 1e-12 {
        spectral_radius.max(1.0)
    } else {
        1.0
    };

    let recommended_solver = if spectral_radius > 1e3 || stiffness_ratio > 1e4 {
        "ros3pr".to_string()
    } else if spectral_radius > 50.0 || stiffness_ratio > 100.0 {
        "semi_implicit_euler".to_string()
    } else if spectral_radius > 10.0 {
        "dopri5".to_string()
    } else {
        "rk4".to_string()
    };

    Ok(JacobianAnalysisResult {
        state_vars: state_vars.to_vec(),
        jacobian,
        symbolic_jacobian,
        eigenvalues,
        spectrum,
        spectral_radius,
        stiffness_ratio,
        recommended_solver,
    })
}

// ---------------------------------------------------------------------------
// PyO3 Wrapper
// ---------------------------------------------------------------------------

#[pyclass(module = "hypo_verify._native", name = "PyAdjointHin")]
pub struct PyAdjointHin {
    state_vars: Vec<String>,
    equations: Vec<(String, CselExpr)>,
}

#[pymethods]
impl PyAdjointHin {
    #[new]
    pub fn new(state_vars: Vec<String>, equations_json: &str) -> PyResult<Self> {
        let eq_map: HashMap<String, CselExpr> = serde_json::from_str(equations_json)
            .map_err(|e| PyValueError::new_err(format!("Invalid equations JSON: {}", e)))?;
        let mut equations = Vec::with_capacity(state_vars.len());
        for var in &state_vars {
            if let Some(expr) = eq_map.get(var) {
                equations.push((var.clone(), expr.clone()));
            } else {
                equations.push((var.clone(), lit(0.0)));
            }
        }
        Ok(Self {
            state_vars,
            equations,
        })
    }

    /// Computes symbolic Jacobian via Reverse-Mode Adjoint HIN and optionally evaluates
    /// the bounded Schur spectrum at `state_env_json` with the Python GIL released.
    #[pyo3(signature = (state_env_json, compute_spectrum = true))]
    pub fn analyze(
        &self,
        py: Python<'_>,
        state_env_json: &str,
        compute_spectrum: bool,
    ) -> PyResult<String> {
        let env: HashMap<String, f64> = serde_json::from_str(state_env_json)
            .map_err(|e| PyValueError::new_err(format!("Invalid state_env JSON: {}", e)))?;
        let state_vars = self.state_vars.clone();
        let equations = self.equations.clone();

        let result = py
            .allow_threads(move || {
                analyze_jacobian_spectrum_opts(&state_vars, &equations, &env, compute_spectrum)
            })
            .map_err(PyValueError::new_err)?;

        serde_json::to_string(&result)
            .map_err(|e| PyValueError::new_err(format!("Serialization error: {}", e)))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_stiff_robertson_jacobian_spectrum() {
        // Stiff linear decay: dx/dt = -1e6 * x + y, dy/dt = x - y
        let state_vars = vec!["x".to_string(), "y".to_string()];
        let eq_x = CselExpr::Binary {
            op: "+".into(),
            left: Box::new(CselExpr::Binary {
                op: "*".into(),
                left: Box::new(CselExpr::Literal { value: -1e6 }),
                right: Box::new(CselExpr::Symbol { name: "x".into() }),
            }),
            right: Box::new(CselExpr::Symbol { name: "y".into() }),
        };
        let eq_y = CselExpr::Binary {
            op: "-".into(),
            left: Box::new(CselExpr::Symbol { name: "x".into() }),
            right: Box::new(CselExpr::Symbol { name: "y".into() }),
        };
        let env = HashMap::from([("x".into(), 1.0), ("y".into(), 0.0)]);
        let res = analyze_jacobian_spectrum(
            &state_vars,
            &[("x".into(), eq_x), ("y".into(), eq_y)],
            &env,
        )
        .unwrap();
        assert!(res.spectral_radius >= 1e6 - 1.0);
        assert!(res.stiffness_ratio >= 1e5);
        assert_eq!(res.recommended_solver, "ros3pr");
    }

    #[test]
    fn test_adjoint_terminates_for_zero_and_nilpotent_jacobians() {
        for n in 1..=32 {
            let vars: Vec<String> = (0..n).map(|i| format!("x_{}", i)).collect();
            let env: HashMap<String, f64> = vars.iter().map(|v| (v.clone(), 1.0)).collect();

            // 1. All-zero Jacobian (constant outputs)
            let zero_eqs: Vec<(String, CselExpr)> = vars
                .iter()
                .map(|v| (v.clone(), CselExpr::Literal { value: 0.1 }))
                .collect();
            let zres = analyze_jacobian_spectrum(&vars, &zero_eqs, &env).unwrap();
            assert_eq!(zres.eigenvalues.len(), n);
            assert_eq!(zres.spectral_radius, 0.0);

            // 2. Strictly upper-triangular nilpotent Jordan block
            let nilp_eqs: Vec<(String, CselExpr)> = (0..n)
                .map(|i| {
                    if i + 1 < n {
                        (vars[i].clone(), CselExpr::Symbol { name: vars[i + 1].clone() })
                    } else {
                        (vars[i].clone(), CselExpr::Literal { value: 0.0 })
                    }
                })
                .collect();
            let nres = analyze_jacobian_spectrum(&vars, &nilp_eqs, &env).unwrap();
            assert_eq!(nres.eigenvalues.len(), n);
            assert_eq!(nres.spectral_radius, 0.0);

            // 3. compute_spectrum = false skips Schur entirely
            let no_spec = analyze_jacobian_spectrum_opts(&vars, &nilp_eqs, &env, false).unwrap();
            assert!(no_spec.spectrum.is_none());
            assert!(no_spec.eigenvalues.is_empty());
        }
    }
}

#[cfg(test)]
mod certificate_extension_tests {
    use super::*;

    fn sym() -> CselExpr { CselExpr::Symbol { name: "x".into() } }
    fn num(v: f64) -> CselExpr { lit(v) }
    fn bin(op: &str, l: CselExpr, r: CselExpr) -> CselExpr { binary(op, l, r) }
    fn c1(f: &str, a: CselExpr) -> CselExpr { call1(f, a) }

    fn at(e: &CselExpr, x: f64) -> IntervalF64 {
        let mut env = HashMap::new();
        env.insert("x".to_string(), IntervalF64::point(x));
        eval_interval(e, &env).unwrap()
    }
    fn mid(i: IntervalF64) -> f64 { 0.5 * (i.lo + i.hi) }

    fn suite() -> Vec<(&'static str, CselExpr, f64, f64)> {
        vec![
            ("sin(x*x)", c1("sin", bin("*", sym(), sym())), -2.0, 2.0),
            ("cos(x)+tanh(x)", bin("+", c1("cos", sym()), c1("tanh", sym())), -3.0, 3.0),
            ("x^3 - 2*x^2", bin("-", bin("^", sym(), num(3.0)), bin("*", num(2.0), bin("^", sym(), num(2.0)))), -2.0, 2.5),
            ("x^0.5 + x^-1", bin("+", bin("^", sym(), num(0.5)), bin("^", sym(), num(-1.0))), 0.3, 4.0),
            ("erf(x/2)*exp(x)", bin("*", c1("erf", bin("/", sym(), num(2.0))), c1("exp", sym())), -2.0, 2.0),
            ("pow(x,4)", CselExpr::Call { func: "pow".into(), args: vec![sym(), num(4.0)] }, -1.5, 1.5),
            ("x^(-3.5) with a signed literal exponent", bin("^", sym(), CselExpr::Unary { op: "-".into(), arg: Box::new(num(3.5)) }), 0.3, 4.0),
            ("x^(-(7.0/2.0)) with a folded ratio exponent", bin("^", sym(), CselExpr::Unary { op: "-".into(), arg: Box::new(bin("/", num(7.0), num(2.0))) }), 0.3, 4.0),
            ("x^(-0.5)", bin("^", sym(), num(-0.5)), 0.3, 4.0),
            ("isentropic (1 + 0.2 x^2)^(-3.5)", bin("^", bin("+", num(1.0), bin("*", num(0.2), bin("^", sym(), num(2.0)))),
                CselExpr::Unary { op: "-".into(), arg: Box::new(bin("/", num(7.0), num(2.0))) }), 0.4, 3.0),
            ("pow(x, -(7/2))", CselExpr::Call { func: "pow".into(), args: vec![sym(), CselExpr::Unary { op: "-".into(), arg: Box::new(bin("/", num(7.0), num(2.0))) }] }, 0.3, 4.0),
        ]
    }

    #[test]
    fn symbolic_derivative_matches_central_finite_difference() {
        for (name, e, lo, hi) in suite() {
            let d = certificate_derivative(&e, "x").unwrap_or_else(|err| panic!("{name}: {err}"));
            for k in 1..20 {
                let x = lo + (hi - lo) * (k as f64) / 20.0;
                let h = 1e-6;
                let fd = (mid(at(&e, x + h)) - mid(at(&e, x - h))) / (2.0 * h);
                let an = mid(at(&d, x));
                assert!((fd - an).abs() <= 1e-5 * (1.0 + an.abs()), "{name} at {x}: fd {fd} vs analytic {an}");
            }
        }
    }

    #[test]
    fn interval_extensions_contain_every_sampled_value_of_f_and_its_derivative() {
        for (name, e, lo, hi) in suite() {
            let d = certificate_derivative(&e, "x").unwrap();
            for w in [0.05, 0.4, 1.3] {
                let mut a = lo;
                while a + w <= hi {
                    let mut env = HashMap::new();
                    env.insert("x".to_string(), IntervalF64 { lo: a, hi: a + w });
                    let fi = eval_interval(&e, &env).unwrap();
                    let di = eval_interval(&d, &env).unwrap();
                    for k in 0..=40 {
                        let x = a + w * (k as f64) / 40.0;
                        let (fv, dv) = (mid(at(&e, x)), mid(at(&d, x)));
                        assert!(fi.lo <= fv && fv <= fi.hi, "{name} f({x}) = {fv} outside [{}, {}]", fi.lo, fi.hi);
                        assert!(di.lo <= dv && dv <= di.hi, "{name} f'({x}) = {dv} outside [{}, {}]", di.lo, di.hi);
                    }
                    a += w * 0.9;
                }
            }
        }
    }

    #[test]
    fn trig_intervals_are_tight_on_monotone_pieces_and_exact_at_extrema() {
        let mut env = HashMap::new();
        env.insert("x".to_string(), IntervalF64 { lo: 0.1, hi: 0.2 });
        let s = eval_interval(&c1("sin", sym()), &env).unwrap();
        assert!(s.hi < 0.21 && s.lo > 0.09, "sin over a small monotone piece must be tight: {s:?}");
        env.insert("x".to_string(), IntervalF64 { lo: 1.0, hi: 2.0 });
        let s = eval_interval(&c1("sin", sym()), &env).unwrap();
        assert!(s.hi >= 1.0 - 1e-15 && s.hi <= 1.0, "sin over a range containing pi/2 reaches 1: {s:?}");
    }

    fn iv(lo: f64, hi: f64) -> IntervalF64 { IntervalF64 { lo, hi } }

    #[test]
    fn interval_abs_is_the_exact_range_of_the_magnitude() {
        let (p, n, z) = (iv(2.0, 5.0).abs(), iv(-5.0, -2.0).abs(), iv(-3.0, 7.0).abs());
        assert_eq!((p.lo, p.hi), (2.0, 5.0));          // non-negative: unchanged
        assert_eq!((n.lo, n.hi), (2.0, 5.0));          // non-positive: reflected
        assert_eq!((z.lo, z.hi), (0.0, 7.0));          // straddling zero: [0, max(|a|, |b|)]
        let z2 = iv(-9.0, 4.0).abs();
        assert_eq!((z2.lo, z2.hi), (0.0, 9.0));
        let t = iv(0.0, 3.0).abs();
        assert_eq!((t.lo, t.hi), (0.0, 3.0));           // touching zero from above
        let u = iv(-3.0, 0.0).abs();
        assert_eq!((u.lo, u.hi), (0.0, 3.0));           // touching zero from below
    }

    #[test]
    fn abs_and_fabs_are_evaluated_by_the_interval_evaluator_and_contain_every_point_value() {
        let e = c1("abs", bin("-", sym(), num(1.0)));
        for (lo, hi) in [(-3.0, -2.0), (2.0, 4.0), (-1.0, 3.0), (0.5, 1.5)] {
            let mut env = HashMap::new();
            env.insert("x".to_string(), iv(lo, hi));
            let out = eval_interval(&e, &env).unwrap();
            assert_eq!(out.lo, eval_interval(&c1("fabs", bin("-", sym(), num(1.0))), &env).unwrap().lo);
            for k in 0..=40 {
                let x = lo + (hi - lo) * f64::from(k) / 40.0;
                let v = (x - 1.0).abs();
                assert!(out.lo <= v && v <= out.hi, "|x - 1| at {x} = {v} outside [{}, {}]", out.lo, out.hi);
            }
        }
    }

    #[test]
    fn abs_derivative_encloses_both_branch_slopes_across_the_kink() {
        let d = certificate_derivative(&c1("abs", sym()), "x").unwrap();
        for (lo, hi) in [(-2.0, -1.0), (1.0, 2.0), (-1.0, 1.0)] {
            let mut env = HashMap::new();
            env.insert("x".to_string(), iv(lo, hi));
            let g = eval_interval(&d, &env).unwrap();
            assert!(g.lo <= -1.0 && 1.0 <= g.hi, "Clarke gradient of |x| over [{lo}, {hi}] must contain -1 and +1: {g:?}");
        }
    }

    #[test]
    fn branch_and_bound_certifies_a_bound_through_an_abs() {
        // refuted means node < 0 on the whole box: |x - y| - 0.5 < 0 because |x - y| <= 0.4 over [0, 0.4]^2
        let gap = || c1("abs", bin("-", CselExpr::Symbol { name: "x0".into() }, CselExpr::Symbol { name: "x1".into() }));
        let json = serde_json::to_string(&bin("-", gap(), num(0.5))).unwrap();
        let r = branch_and_bound_refute_budget(&json, &[0.0, 0.0], &[0.4, 0.4], 0.0, 4096, 20_000).unwrap();
        assert!(r.refuted && !r.budget_exhausted, "{r:?}");
        // |x - y| reaches 0.4 > 0.3 inside the box, so |x - y| - 0.3 < 0 is false there and must never be reported refuted
        let json = serde_json::to_string(&bin("-", gap(), num(0.3))).unwrap();
        let r = branch_and_bound_refute_budget(&json, &[0.0, 0.0], &[0.4, 0.4], 0.0, 4096, 20_000).unwrap();
        assert!(!r.refuted, "{r:?}");
    }

    #[test]
    fn unsupported_forms_fail_closed() {
        assert!(certificate_derivative(&bin("^", sym(), sym()), "x").is_err()); // variable exponent
        assert!(certificate_derivative(&c1("gamma", sym()), "x").is_err());
        let mut env = HashMap::new();
        env.insert("x".to_string(), IntervalF64 { lo: -1.0, hi: 1.0 });
        assert!(eval_interval(&bin("^", sym(), num(0.5)), &env).is_err()); // fractional power over a non-positive base
    }

    #[test]
    fn negative_and_fractional_constant_powers_fail_closed_unless_the_base_is_strictly_positive() {
        let env = |lo: f64, hi: f64| HashMap::from([("x".to_string(), IntervalF64 { lo, hi })]);
        for exponent in [-3.5, -0.5, -7.0 / 2.0] {
            let e = bin("^", sym(), CselExpr::Unary { op: "-".into(), arg: Box::new(num(-exponent)) });
            for (lo, hi) in [(-1.0, 2.0), (0.0, 2.0), (-2.0, -1.0), (-0.0, 0.0)] {
                assert!(eval_interval(&e, &env(lo, hi)).is_err(), "x^{exponent} on [{lo}, {hi}] must fail closed");
            }
            let ok = eval_interval(&e, &env(0.5, 2.0)).unwrap();
            let (a, b) = (0.5f64.powf(exponent), 2.0f64.powf(exponent));
            assert!(ok.lo <= a.min(b) && ok.hi >= a.max(b), "{ok:?} must enclose [{}, {}]", a.min(b), a.max(b));
            assert!(ok.lo > 0.0 && ok.hi.is_finite());
        }
        // a non-constant exponent (a symbol, or a call on a symbol) is never folded
        assert!(eval_interval(&bin("^", sym(), sym()), &env(1.0, 2.0)).is_err());
        assert!(eval_interval(&bin("^", sym(), c1("exp", sym())), &env(1.0, 2.0)).is_err());
        // division by a constant zero is not a constant exponent
        assert!(eval_interval(&bin("^", sym(), bin("/", num(1.0), num(0.0))), &env(1.0, 2.0)).is_err());
        assert!(certificate_derivative(&bin("^", sym(), c1("sin", sym())), "x").is_err());
    }

    #[test]
    fn min_max_intervals_and_clarke_hull_derivative_enclose_every_sampled_value() {
        let x = || CselExpr::Symbol { name: "x".into() };
        let two_x = || CselExpr::Binary { op: "*".into(), left: Box::new(CselExpr::Literal { value: 2.0 }), right: Box::new(x()) };
        let flat = || CselExpr::Binary { op: "-".into(), left: Box::new(CselExpr::Literal { value: 1.0 }), right: Box::new(x()) };
        for func in ["min", "max"] {
            let e = CselExpr::Call { func: func.into(), args: vec![two_x(), flat()] };
            let d = certificate_derivative(&e, "x").unwrap();
            let env = |lo: f64, hi: f64| HashMap::from([("x".to_string(), IntervalF64 { lo, hi })]);
            for (lo, hi) in [(-1.0, 0.2), (0.2, 0.9), (0.0, 2.0)] {
                let (iv, div) = (eval_interval(&e, &env(lo, hi)).unwrap(), eval_interval(&d, &env(lo, hi)).unwrap());
                for k in 0..=50 {
                    let t = lo + (hi - lo) * (k as f64) / 50.0;
                    let v = if func == "min" { (2.0 * t).min(1.0 - t) } else { (2.0 * t).max(1.0 - t) };
                    assert!(iv.lo <= v && v <= iv.hi, "{func} value {v} outside {iv:?}");
                    let slope = if (func == "min") == (2.0 * t < 1.0 - t) { 2.0 } else { -1.0 };
                    assert!(div.lo <= slope && slope <= div.hi, "{func} slope {slope} outside {div:?}");
                }
            }
        }
    }
}
