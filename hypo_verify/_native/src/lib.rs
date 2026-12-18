//! PyO3 bindings for the Falsum native core.
//!
//! Exposes the SciIR v2 toolchain (parser, scope/SI checker, RFC 8785 JCS + domain-separated
//! BLAKE3 sealing), the native ODE / Monte-Carlo / fixed-point / sweep solvers, the
//! holographic-HIN purity and dimension checker, the CSEL e-graph equivalence engine and the
//! interval / adjoint certificates used by the 8-gate epistemic engine.

#![allow(dead_code)]

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

mod adjoint;
mod buckingham_pi;
mod csel_egraph;
mod expr_ast;
mod expr_parser;
mod functions;
mod global_opt;
mod his;
mod holographic_hin;
mod kernel_compiler;
mod sci_ir;
mod scope_check;
mod solvers;
mod special;
mod wire_types;
#[cfg(test)]
mod epistemic_tests;

use adjoint::{evaluate_interval_f64, PyAdjointHin};
use holographic_hin::PyHolographicHin;

fn epistemic_json<T: serde::Serialize>(value: T) -> Result<String, String> {
    serde_json::to_string(&value).map_err(|e| e.to_string())
}

#[pyfunction]
fn py_compute_ihcg_digest(py: Python<'_>, ihcg_json: &str) -> PyResult<String> {
    py.allow_threads(|| his::compute_ihcg_digest(ihcg_json)).map_err(PyValueError::new_err)
}

#[pyfunction]
fn py_compute_ihcg_stage_chain(py: Python<'_>, prev_hash: &str, delta_json: &str) -> PyResult<String> {
    py.allow_threads(|| his::compute_ihcg_stage_chain(prev_hash,delta_json)).map_err(PyValueError::new_err)
}

#[pyfunction]
fn py_compute_cds_digests(py: Python<'_>, canon_model: &str, canon_claim: &str, domain_and_verdict: &str) -> PyResult<String> {
    py.allow_threads(|| epistemic_json(his::compute_cds_digests(canon_model,canon_claim,domain_and_verdict))).map_err(PyValueError::new_err)
}

#[pyfunction]
fn py_compute_certificate_receipt(py: Python<'_>, payload_json: &str) -> PyResult<String> {
    py.allow_threads(|| his::compute_certificate_receipt(payload_json)).map_err(PyValueError::new_err)
}

#[pyfunction]
fn py_jcs_canonicalize(py: Python<'_>, json_str: &str) -> PyResult<String> {
    py.allow_threads(|| his::jcs_canonicalize_str(json_str)).map_err(PyValueError::new_err)
}

#[pyfunction]
fn seal_sciir_ihcg(py: Python<'_>, sciir_json: &str) -> PyResult<String> {
    py.allow_threads(|| his::seal_sciir_ihcg(sciir_json).and_then(epistemic_json))
        .map_err(PyValueError::new_err)
}

#[pyfunction]
fn py_domain_commit_json(py: Python<'_>, domain_byte: u8, json_str: &str) -> PyResult<String> {
    py.allow_threads(|| his::commit_jcs_json(domain_byte, json_str))
        .map_err(PyValueError::new_err)
}

#[pyfunction]
fn py_domain_commit_raw(py: Python<'_>, domain_byte: u8, raw_bytes: &[u8]) -> PyResult<String> {
    let owned = raw_bytes.to_vec();
    Ok(py.allow_threads(|| his::domain_byte_blake3_hex(domain_byte, &owned)))
}

#[pyfunction]
fn py_parse_sci_expr(py: Python<'_>, expr: &str) -> PyResult<String> {
    py.allow_threads(|| expr_parser::parse_expr(expr).and_then(epistemic_json))
        .map_err(PyValueError::new_err)
}

#[pyfunction]
fn py_expr_parse(py: Python<'_>, text: &str, dialect: &str) -> PyResult<String> {
    py.allow_threads(|| expr_ast::parse_expr_v1(text, dialect).and_then(epistemic_json))
        .map_err(PyValueError::new_err)
}

#[pyfunction]
fn py_expr_canonicalize(py: Python<'_>, expr_json: &str) -> PyResult<String> {
    py.allow_threads(|| {
        let e: expr_ast::Expr = expr_ast::parse_expr_json_checked(expr_json)?;
        epistemic_json(expr_ast::canonicalize(e))
    })
    .map_err(PyValueError::new_err)
}

#[pyfunction]
fn py_expr_render(py: Python<'_>, expr_json: &str, dialect: &str) -> PyResult<String> {
    py.allow_threads(|| {
        let e: expr_ast::Expr = expr_ast::parse_expr_json_checked(expr_json)?;
        expr_ast::render_expr(&e, dialect)
    })
    .map_err(PyValueError::new_err)
}

/// Continuous extremum `(value, time)` of sampled trajectory data over a closed window (cubic dense output; fail closed).
#[pyfunction]
#[pyo3(signature = (times, values, window_low=None, window_high=None, minimum=false, fold_abs=false))]
fn py_windowed_trajectory_peak(times: Vec<f64>, values: Vec<f64>, window_low: Option<f64>, window_high: Option<f64>, minimum: bool, fold_abs: bool) -> PyResult<(f64, f64)> {
    let window = match (window_low, window_high) {
        (Some(lo), Some(hi)) => Some((lo, hi)),
        (None, None) => None,
        _ => return Err(PyValueError::new_err("a window needs both ends")),
    };
    solvers::ode::windowed_trajectory_peak(&times, &values, window, minimum, fold_abs).map_err(PyValueError::new_err)
}

#[pyfunction]
fn py_function_registry_spec() -> PyResult<String> {
    functions::registry_json().map_err(PyValueError::new_err)
}

#[pyfunction]
fn py_scope_check_sci_ir(py: Python<'_>, scope_req_json: &str) -> PyResult<String> {
    py.allow_threads(|| -> Result<String, String> {
        let req: scope_check::ScopeCheckRequest = serde_json::from_str(scope_req_json)
            .map_err(|e| format!("ScopeCheckRequest parse error: {e}"))?;
        let resp = scope_check::check_scope_and_lower(&req);
        epistemic_json(resp)
    })
    .map_err(PyValueError::new_err)
}

#[pyfunction]
fn py_compute_diagonal_scales(py: Python<'_>, sciir_json: &str) -> PyResult<String> {
    py.allow_threads(|| -> Result<String, String> {
        let ir: sci_ir::SciIR = serde_json::from_str(sciir_json).map_err(|e| e.to_string())?;
        ir.validate()?;
        epistemic_json(buckingham_pi::compute_diagonal_affine_scales(&ir))
    })
    .map_err(PyValueError::new_err)
}

#[pyfunction]
fn py_solve_sciir_ode(py: Python<'_>, sciir_json: &str) -> PyResult<String> {
    py.allow_threads(|| -> Result<String, String> {
        let ir: sci_ir::SciIR = serde_json::from_str(sciir_json).map_err(|e| e.to_string())?;
        ir.validate()?;
        solvers::ode::integrate_sci_ir_ode(&ir, None).and_then(epistemic_json)
    })
    .map_err(PyValueError::new_err)
}

#[pyfunction]
fn py_solve_sciir_mc(py: Python<'_>, sciir_json: &str) -> PyResult<String> {
    py.allow_threads(|| -> Result<String, String> {
        let ir: sci_ir::SciIR = serde_json::from_str(sciir_json).map_err(|e| e.to_string())?;
        ir.validate()?;
        solvers::mc::run_sci_ir_monte_carlo(&ir, None).and_then(epistemic_json)
    })
    .map_err(PyValueError::new_err)
}

#[pyfunction]
fn py_solve_sciir_fixed_point(py: Python<'_>, sciir_json: &str) -> PyResult<String> {
    py.allow_threads(|| -> Result<String, String> {
        let ir: sci_ir::SciIR = serde_json::from_str(sciir_json).map_err(|e| e.to_string())?;
        ir.validate()?;
        solvers::fixed_point::solve_sci_ir_fixed_point(&ir, None).and_then(epistemic_json)
    })
    .map_err(PyValueError::new_err)
}

#[pyfunction]
fn py_solve_sciir_sweep(py: Python<'_>, sciir_json: &str) -> PyResult<String> {
    py.allow_threads(|| -> Result<String, String> {
        let ir: sci_ir::SciIR = serde_json::from_str(sciir_json).map_err(|e| e.to_string())?;
        ir.validate()?;
        solvers::sweep::run_sci_ir_sweep(&ir).and_then(epistemic_json)
    })
    .map_err(PyValueError::new_err)
}

#[pyfunction]
fn py_validate_mprk22_alpha(alpha: f64) -> PyResult<bool> {
    solvers::ode::validate_mprk22_alpha(alpha)
        .map(|_| true)
        .map_err(PyValueError::new_err)
}

#[pyfunction]
fn py_clopper_pearson_ci(k: u64, n: u64, alpha: f64) -> PyResult<(f64, f64)> {
    Ok(solvers::mc::clopper_pearson_ci(k, n, alpha))
}

#[pyfunction]
fn py_certify_lyapunov_stability(py: Python<'_>, jacobian: Vec<Vec<f64>>) -> PyResult<String> {
    py.allow_threads(|| {
        let cert = solvers::fixed_point::certify_stability_3tier(&jacobian);
        epistemic_json(cert)
    })
    .map_err(PyValueError::new_err)
}

#[pyfunction]
fn py_verify_observational_purity(py: Python<'_>, wires_json: &str, writes_json: &str) -> PyResult<String> {
    py.allow_threads(|| -> Result<String,String> {
        let wires = serde_json::from_str(wires_json).map_err(|e| e.to_string())?;
        let writes: Vec<holographic_hin::SlotWriteOp> = serde_json::from_str(writes_json).map_err(|e| e.to_string())?;
        match holographic_hin::verify_observational_purity(&wires,&writes) {
            Ok(report) => epistemic_json(report),
            Err(violations) => epistemic_json(serde_json::json!({"valid":false,"violations":violations})),
        }
    }).map_err(PyValueError::new_err)
}

#[pyfunction]
#[pyo3(signature = (lhs, rhs, iter_limit=30, node_limit=20000, time_limit_ms=1500))]
fn py_check_algebraic_equivalence(py: Python<'_>, lhs: &str, rhs: &str, iter_limit: usize, node_limit: usize, time_limit_ms: u64) -> PyResult<String> {
    py.allow_threads(|| csel_egraph::check_algebraic_equivalence(lhs,rhs,iter_limit,node_limit,time_limit_ms).and_then(epistemic_json)).map_err(PyValueError::new_err)
}

#[pyfunction]
fn py_canonicalize_csel_expr(py: Python<'_>, expr: &str) -> PyResult<String> {
    py.allow_threads(|| csel_egraph::canonicalize_csel_expr(expr)).map_err(PyValueError::new_err)
}

#[pyfunction]
#[pyo3(signature = (eqs_json, max_aut_branches=64))]
fn py_compute_alpha_canonical_system(py: Python<'_>, eqs_json: &str, max_aut_branches: usize) -> PyResult<String> {
    py.allow_threads(|| -> Result<String,String> {
        let eqs: Vec<csel_egraph::TaggedCselEq> = serde_json::from_str(eqs_json).map_err(|e| e.to_string())?;
        csel_egraph::compute_alpha_canonical_system(&eqs,max_aut_branches).and_then(epistemic_json)
    }).map_err(PyValueError::new_err)
}

#[pyfunction]
#[pyo3(signature = (s_stack, dead_tol=1e-10, svd_tol=1e-10))]
fn py_compute_sensitivity_svd(py: Python<'_>, s_stack: Vec<Vec<f64>>, dead_tol: f64, svd_tol: f64) -> PyResult<String> {
    py.allow_threads(|| adjoint::compute_sensitivity_svd(&s_stack,dead_tol,svd_tol).and_then(epistemic_json)).map_err(PyValueError::new_err)
}

#[pyfunction]
fn py_compute_ift_equilibrium_sensitivity(py: Python<'_>, jx: Vec<Vec<f64>>, jth: Vec<Vec<f64>>, dy_dx: Vec<Vec<f64>>, dy_dth: Vec<Vec<f64>>) -> PyResult<String> {
    py.allow_threads(|| adjoint::compute_ift_equilibrium_sensitivity(&jx,&jth,&dy_dx,&dy_dth).and_then(epistemic_json)).map_err(PyValueError::new_err)
}

#[pyfunction]
fn py_certify_krawczyk_fixed_point(py: Python<'_>, exprs: Vec<String>, z_center: Vec<f64>, rad: f64) -> PyResult<String> {
    py.allow_threads(|| adjoint::certify_krawczyk_fixed_point(&exprs,&z_center,rad).and_then(epistemic_json)).map_err(PyValueError::new_err)
}

#[pyfunction]
fn py_certify_interval_stability(py: Python<'_>, j_iv_json: &str) -> PyResult<String> {
    py.allow_threads(|| -> Result<String,String> {
        let matrix: Vec<Vec<adjoint::IntervalF64>> = serde_json::from_str(j_iv_json).map_err(|e| e.to_string())?;
        adjoint::certify_interval_stability(&matrix).and_then(epistemic_json)
    }).map_err(PyValueError::new_err)
}

#[pyfunction]
#[pyo3(signature = (margin_expr, box_lo, box_hi, eps_total, max_boxes=32768, budget_ms=1500))]
fn py_branch_and_bound_refute(py: Python<'_>, margin_expr: &str, box_lo: Vec<f64>, box_hi: Vec<f64>, eps_total: f64, max_boxes: usize, budget_ms: u64) -> PyResult<String> {
    py.allow_threads(|| adjoint::branch_and_bound_refute_budget(margin_expr,&box_lo,&box_hi,eps_total,max_boxes,budget_ms).and_then(epistemic_json)).map_err(PyValueError::new_err)
}

#[pyfunction]
#[pyo3(signature = (expr_json, box_lo, box_hi, abs_tol, max_boxes=65536, budget_ms=5000))]
fn py_certified_global_max(py: Python<'_>, expr_json: &str, box_lo: Vec<f64>, box_hi: Vec<f64>, abs_tol: f64, max_boxes: usize, budget_ms: u64) -> PyResult<String> {
    py.allow_threads(|| global_opt::certified_global_max(expr_json,&box_lo,&box_hi,abs_tol,max_boxes,budget_ms).and_then(epistemic_json)).map_err(PyValueError::new_err)
}

#[pymodule]
fn _native(_py: Python<'_>, m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(py_compute_ihcg_digest, m)?)?;
    m.add_function(wrap_pyfunction!(py_compute_ihcg_stage_chain, m)?)?;
    m.add_function(wrap_pyfunction!(py_compute_cds_digests, m)?)?;
    m.add_function(wrap_pyfunction!(py_compute_certificate_receipt, m)?)?;
    m.add_function(wrap_pyfunction!(py_jcs_canonicalize, m)?)?;
    m.add_function(wrap_pyfunction!(seal_sciir_ihcg, m)?)?;
    m.add_function(wrap_pyfunction!(py_domain_commit_json, m)?)?;
    m.add_function(wrap_pyfunction!(py_domain_commit_raw, m)?)?;
    m.add_function(wrap_pyfunction!(py_parse_sci_expr, m)?)?;
    m.add_function(wrap_pyfunction!(py_expr_parse, m)?)?;
    m.add_function(wrap_pyfunction!(py_expr_canonicalize, m)?)?;
    m.add_function(wrap_pyfunction!(py_expr_render, m)?)?;
    m.add_function(wrap_pyfunction!(py_function_registry_spec, m)?)?;
    m.add_function(wrap_pyfunction!(py_scope_check_sci_ir, m)?)?;
    m.add_function(wrap_pyfunction!(py_compute_diagonal_scales, m)?)?;
    m.add_function(wrap_pyfunction!(py_solve_sciir_ode, m)?)?;
    m.add_function(wrap_pyfunction!(py_solve_sciir_mc, m)?)?;
    m.add_function(wrap_pyfunction!(py_solve_sciir_fixed_point, m)?)?;
    m.add_function(wrap_pyfunction!(py_solve_sciir_sweep, m)?)?;
    m.add_function(wrap_pyfunction!(py_validate_mprk22_alpha, m)?)?;
    m.add_function(wrap_pyfunction!(py_clopper_pearson_ci, m)?)?;
    m.add_function(wrap_pyfunction!(py_certify_lyapunov_stability, m)?)?;
    m.add_function(wrap_pyfunction!(py_verify_observational_purity, m)?)?;
    m.add_function(wrap_pyfunction!(py_check_algebraic_equivalence, m)?)?;
    m.add_function(wrap_pyfunction!(py_canonicalize_csel_expr, m)?)?;
    m.add_function(wrap_pyfunction!(py_compute_alpha_canonical_system, m)?)?;
    m.add_function(wrap_pyfunction!(py_compute_sensitivity_svd, m)?)?;
    m.add_function(wrap_pyfunction!(py_compute_ift_equilibrium_sensitivity, m)?)?;
    m.add_function(wrap_pyfunction!(py_certify_krawczyk_fixed_point, m)?)?;
    m.add_function(wrap_pyfunction!(py_certify_interval_stability, m)?)?;
    m.add_function(wrap_pyfunction!(py_branch_and_bound_refute, m)?)?;
    m.add_function(wrap_pyfunction!(py_certified_global_max, m)?)?;
    m.add_function(wrap_pyfunction!(py_windowed_trajectory_peak, m)?)?;
    m.add_function(wrap_pyfunction!(evaluate_interval_f64, m)?)?;
    m.add_class::<PyHolographicHin>()?;
    m.add_class::<PyAdjointHin>()?;
    Ok(())
}
