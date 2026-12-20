//! artifax_sim_runtime: the precompiled, deterministic numerical core linked by every generated simulator.
//!
//! Generated crates contain only `comp_<id>.rs` kernels and the sealed system JSON; solvers, integrators, the
//! optimizer and the Runtime Validity Monitor live here. Pure Rust, `libm` transcendental functions, no `unsafe`.
#![forbid(unsafe_code)]

pub mod math_ops;
pub mod ode;
pub mod optimizer;
pub mod scc_solver;
pub mod system;

use std::collections::BTreeMap;
use std::io::{Read, Write};

use serde::Serialize;
use serde_json::{json, Value};

pub use system::{ComponentDef, EvalStatus, InputDecl, Kind, PointResult, StateDecl, System, SystemSpec, UnknownDecl};

pub const PROTOCOL_VERSION: &str = "artifax.sim.v1";

#[derive(Serialize)]
struct ParetoPoint {
    design: BTreeMap<String, f64>,
    objectives: BTreeMap<String, f64>,
    constraints: BTreeMap<String, f64>,
    slacks: BTreeMap<String, f64>,
    thresholds: BTreeMap<String, f64>,
    min_margin: f64,
}

fn design_vec(sys: &System, v: &Value) -> Result<Vec<f64>, String> {
    if let Some(arr) = v.as_array() {
        return arr.iter().map(|x| x.as_f64().ok_or_else(|| "non-numeric design value".to_string())).collect();
    }
    if let Some(obj) = v.as_object() {
        return sys
            .spec
            .design_vars
            .iter()
            .map(|d| obj.get(&d.name).and_then(|x| x.as_f64()).ok_or_else(|| format!("missing design variable {}", d.name)))
            .collect();
    }
    Err("design point must be an array or an object".into())
}

fn to_pareto(r: &PointResult) -> ParetoPoint {
    ParetoPoint { design: r.design.clone(), objectives: r.objectives.clone(), constraints: r.constraints.clone(),
                  slacks: r.slacks.clone(), thresholds: r.thresholds.clone(), min_margin: r.min_margin }
}

fn optimize(sys: &System, req: &Value) -> Value {
    let seed = req.get("seed").and_then(|v| v.as_u64()).unwrap_or(20260101);
    let pop = req.get("population").and_then(|v| v.as_u64()).unwrap_or(32) as usize;
    let gens = req
        .get("generations")
        .and_then(|v| v.as_u64())
        .unwrap_or(25) as usize;
    let (lo, hi) = sys.bounds();
    let mut evals = 0usize;
    let mut extrapolated: Vec<PointResult> = Vec::new();
    let mut eval = |x: &[f64]| {
        evals += 1;
        let r = sys.evaluate(x);
        let (f, cv) = sys.penalized(&r);
        if r.status == EvalStatus::UnverifiedExtrapolation && r.slacks.values().all(|s| *s >= 0.0) {
            extrapolated.push(r);
        }
        (f, cv)
    };
    let optimization = optimizer::nsga2_polished_with_report(&mut eval, &lo, &hi, pop, gens, seed);
    let polish = optimization.polish;
    let mut final_pop = optimization.population;
    // single-objective local refinement (Nelder-Mead then projected L-BFGS) from the best certified point
    if sys.spec.objectives.len() == 1 {
        if let Some(best) = optimizer::pareto_front(&final_pop).first().cloned() {
            let mut pen = |x: &[f64]| {
                let (f, cv) = eval(x);
                if cv > 0.0 {
                    f64::INFINITY
                } else {
                    f[0]
                }
            };
            let (x1, _) = optimizer::nelder_mead(&mut pen, &best.x, &lo, &hi, 400);
            let (x2, _) = optimizer::lbfgs_box(&mut pen, &x1, &lo, &hi, 60);
            for x in [x1, x2] {
                let (f, cv) = eval(&x);
                final_pop.push(optimizer::Evaluated {
                    x,
                    f,
                    cv,
                    rank: 0,
                    crowd: 0.0,
                });
            }
        }
    }
    let front = optimizer::pareto_front(&final_pop);
    let mut requested: Vec<f64> = sys
        .spec
        .objectives
        .iter()
        .map(|o| {
            o.hv_ref
                .map(|r| if o.direction == "MAXIMIZE" { -r } else { r })
                .unwrap_or(f64::NAN)
        })
        .collect();
    // The control layer pins the first effective reference frame of a run and passes it back in objective coordinates.
    // Treat it as an optional request-level anchor: if a later feasible nadir is worse, effective_reference expands that
    // coordinate conservatively; otherwise cross-cycle plateau deltas stay in exactly the same reference frame.
    if let Some(arr) = req.get("hypervolume_ref").and_then(|v| v.as_array()) {
        for (k, (slot, value)) in requested.iter_mut().zip(arr.iter()).enumerate() {
            if let Some(r) = value.as_f64().filter(|r| r.is_finite()) {
                let direction = sys
                    .spec
                    .objectives
                    .get(k)
                    .map(|o| o.direction.as_str())
                    .unwrap_or("MINIMIZE");
                *slot = if direction == "MAXIMIZE" { -r } else { r };
            }
        }
    }
    let fvals: Vec<Vec<f64>> = front.iter().map(|e| e.f.clone()).collect();
    let (refs, hv_ref_valid) = optimizer::effective_reference(&fvals, &requested);
    let hv = optimizer::hypervolume(&fvals, &refs);
    let refs_original: Vec<f64> = refs
        .iter()
        .zip(&sys.spec.objectives)
        .map(|(r, o)| if o.direction == "MAXIMIZE" { -r } else { *r })
        .collect();
    let mut anchor_values_original: Vec<Option<f64>> = vec![None; sys.spec.objectives.len()];
    for (value, k) in polish.anchor_values.iter().zip(&polish.anchor_objectives) {
        let o = &sys.spec.objectives[*k];
        anchor_values_original[*k] = Some(if o.direction == "MAXIMIZE" { -value } else { *value });
    }
    let anchor_points: Vec<Value> = polish
        .anchor_values
        .iter()
        .zip(&polish.anchor_designs)
        .zip(&polish.anchor_objectives)
        .map(|((value, x), k)| {
            let o = &sys.spec.objectives[*k];
            let original_value = if o.direction == "MAXIMIZE" { -value } else { *value };
            json!({"objective_id": o.id, "objective_value": original_value,
                   "design": sys.spec.design_vars.iter().zip(x).map(|(d, v)| (d.name.clone(), *v)).collect::<BTreeMap<_, _>>()})
        })
        .collect();
    let pareto_hv_valid = hv_ref_valid && hv.map(|v| v.is_finite() && v > 0.0).unwrap_or(false);
    let points: Vec<ParetoPoint> = front
        .iter()
        .map(|e| to_pareto(&sys.evaluate(&e.x)))
        .collect();
    // extrapolation alerts: uncertified probes that dominate at least one certified front point
    let mut alerts: Vec<(f64, Value)> = Vec::new();
    for r in &extrapolated {
        let (f, _) = sys.penalized(r);
        let probe = optimizer::Evaluated {
            x: vec![],
            f: f.clone(),
            cv: 0.0,
            rank: 0,
            crowd: 0.0,
        };
        if front.is_empty() || front.iter().any(|p| optimizer::dominates(&probe, p)) {
            alerts.push((r.min_margin, json!({"design": r.design, "objectives": r.objectives,
                                               "violations": r.violations, "min_margin": r.min_margin})));
        }
    }
    alerts.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(std::cmp::Ordering::Equal));
    alerts.truncate(5);
    json!({"pareto": points, "hypervolume": hv, "evaluations": evals,
           "hypervolume_ref": refs_original, "hypervolume_ref_minimization": refs,
           "hv_ref_valid": hv_ref_valid, "pareto_hv_valid": pareto_hv_valid,
           "anchors_polished": polish.anchors_polished,
           "polish_improved_endpoints": polish.polish_improved_endpoints,
           "endpoint_verified": polish.endpoint_verified,
           "anchor_values": anchor_values_original,
           "anchor_points": anchor_points, "polished_points": polish.polished_points,
           "polish_evaluations": {"nsga": polish.nsga_evaluations, "anchors": polish.anchor_evaluations,
                                  "endpoint_verification": polish.endpoint_verification_evaluations,
                                  "continuation": polish.continuation_evaluations},
           "extrapolation_alerts": alerts.into_iter().map(|a| a.1).collect::<Vec<_>>()})
}

fn sensitivities(sys: &System, x: &[f64]) -> Value {
    let base = sys.evaluate(x);
    let (lo, hi) = sys.bounds();
    let mut out = Vec::new();
    for (j, dv) in sys.spec.design_vars.iter().enumerate() {
        let h = 1e-6 * (hi[j] - lo[j]);
        let mut xp = x.to_vec();
        let mut xm = x.to_vec();
        xp[j] += h;
        xm[j] -= h;
        let (rp, rm) = (sys.evaluate(&xp), sys.evaluate(&xm));
        let metrics = rp.objectives.keys().chain(rp.constraints.keys()).cloned().collect::<Vec<_>>();
        for m in metrics {
            let get = |r: &PointResult| r.objectives.get(&m).or_else(|| r.constraints.get(&m)).copied().unwrap_or(f64::NAN);
            let d = (get(&rp) - get(&rm)) / (2.0 * h);
            let y = get(&base);
            let el = if y != 0.0 { d * x[j] / y } else { 0.0 };
            out.push(json!({"output_symbol": m, "param_symbol": dv.name, "partial_derivative": d,
                            "normalized_elasticity": el, "method": "CENTRAL_FD"}));
        }
    }
    json!({"sensitivities": out, "status": base.status})
}

/// Handle one protocol request against a built system.
pub fn handle(sys: &System, req: &Value) -> Result<Value, String> {
    match req.get("cmd").and_then(|v| v.as_str()) {
        Some("info") => Ok(json!({"protocol": PROTOCOL_VERSION, "model_digest": sys.spec.model_digest,
                                  "design_vars": sys.spec.design_vars, "components": sys.comps.keys().collect::<Vec<_>>()})),
        Some("probe") => {
            let pts = req.get("points").and_then(|v| v.as_array()).ok_or("probe needs points")?;
            let mut results = Vec::with_capacity(pts.len());
            for p in pts {
                results.push(serde_json::to_value(sys.evaluate(&design_vec(sys, p)?)).map_err(|e| e.to_string())?);
            }
            Ok(json!({"results": results}))
        }
        Some("optimize") => Ok(optimize(sys, req)),
        Some("sensitivities") => {
            let x = design_vec(sys, req.get("point").ok_or("sensitivities needs point")?)?;
            Ok(sensitivities(sys, &x))
        }
        other => Err(format!("unknown cmd {other:?}")),
    }
}

/// Entry point of every generated simulator binary: one JSON request on stdin, one JSON response on stdout.
/// Non-finite floats are serialized as null by serde_json; the status field always names why.
pub fn run_main(system_json: &str, defs: &[&ComponentDef]) -> i32 {
    let spec: SystemSpec = match serde_json::from_str(system_json) {
        Ok(s) => s,
        Err(e) => {
            eprintln!("artifax-sim: invalid embedded system spec: {e}");
            return 7;
        }
    };
    let sys = match System::new(spec, defs) {
        Ok(s) => s,
        Err(e) => {
            eprintln!("artifax-sim: {e}");
            return 7;
        }
    };
    let mut input = String::new();
    if std::io::stdin().read_to_string(&mut input).is_err() {
        eprintln!("artifax-sim: cannot read stdin");
        return 2;
    }
    let req: Value = match serde_json::from_str(&input) {
        Ok(v) => v,
        Err(e) => {
            eprintln!("artifax-sim: invalid request JSON: {e}");
            return 2;
        }
    };
    match handle(&sys, &req) {
        Ok(v) => {
            let mut out = std::io::stdout().lock();
            let _ = writeln!(out, "{}", v);
            0
        }
        Err(e) => {
            eprintln!("artifax-sim: {e}");
            2
        }
    }
}

#[cfg(test)]
mod tests {
    use super::system::*;
    use super::*;

    fn a_assign(v: &mut [f64]) {
        v[1] = 2.0 * v[0];
    }
    fn b_assign(v: &mut [f64]) {
        v[2] = 0.5 * v[0] + 1.0 + 0.0 * v[1];
    }
    static A: ComponentDef = ComponentDef {
        id: "aa", kind: Kind::Algebraic, vars: &["x", "y"],
        inputs: &[InputDecl { name: "x", var: 0, lo: 0.0, hi: 10.0, default: f64::NAN }],
        unknowns: &[], states: &[], time_var: None, t_start: 0.0, t_end: 0.0, steps: 0,
        residual: noop_residual, rates: noop_rates, assign: a_assign,
    };
    static B: ComponentDef = ComponentDef {
        id: "bb", kind: Kind::Algebraic, vars: &["y", "k", "z"],
        inputs: &[InputDecl { name: "y", var: 0, lo: 0.0, hi: 100.0, default: f64::NAN },
                  InputDecl { name: "k", var: 1, lo: f64::NAN, hi: f64::NAN, default: 3.0 }],
        unknowns: &[], states: &[], time_var: None, t_start: 0.0, t_end: 0.0, steps: 0,
        residual: noop_residual, rates: noop_rates, assign: b_assign,
    };
    fn wire(s: &str, sp: &str, d: &str, dp: &str, torn: bool) -> Wire {
        Wire { src_c: s.into(), src_p: sp.into(), dst_c: d.into(), dst_p: dp.into(), scale: 1.0, offset: 0.0, torn }
    }
    fn spec(cyclic: bool) -> SystemSpec {
        let mut wires = vec![wire("$DESIGN_VAR", "x", "aa", "x", false), wire("aa", "y", "bb", "y", false)];
        let blocks = if cyclic {
            wires.push(wire("bb", "z", "aa", "x", true));
            wires.remove(0);
            vec![Block { ids: vec!["aa".into(), "bb".into()], strategy: "DEUFLHARD_NEWTON_ANDERSON".into() }]
        } else {
            vec![Block { ids: vec!["aa".into()], strategy: "SEQUENTIAL_EVAL".into() },
                 Block { ids: vec!["bb".into()], strategy: "SEQUENTIAL_EVAL".into() }]
        };
        SystemSpec { model_digest: "0".repeat(64), design_vars: vec![DesignVar { name: "x".into(), lo: 0.0, hi: 20.0 }],
                     constants: BTreeMap::new(), wires, blocks,
                     objectives: vec![Objective { id: "zmax".into(), src_c: "bb".into(), src_p: "z".into(),
                                                  direction: "MAXIMIZE".into(), hv_ref: Some(0.0) }],
                     constraints: vec![Constraint { id: "ylim".into(), src_c: "aa".into(), src_p: "y".into(),
                                                    comparator: "<=".into(), threshold: 16.0,
                                                    rhs_c: None, rhs_p: None }] }
    }

    #[test]
    fn sequential_eval_and_validity_monitor() {
        let sys = System::new(spec(false), &[&A, &B]).unwrap();
        let r = sys.evaluate(&[4.0]);
        assert_eq!(r.status, EvalStatus::CertifiedInDomain);
        assert_eq!(r.objectives["zmax"], 5.0);
        assert_eq!(r.slacks["ylim"], 8.0);
        let r = sys.evaluate(&[12.0]);
        assert_eq!(r.status, EvalStatus::UnverifiedExtrapolation);
        assert_eq!(r.violations.len(), 1);
        assert_eq!(r.violations[0].port_name, "x");
        assert!((r.violations[0].signed_margin + 0.2).abs() < 1e-15);
    }

    #[test]
    fn torn_cycle_converges() {
        // x = z, y = 2x, z = 0.5 y + 1  ->  x = x + 1 has no fixed point: must fail closed, never loop forever
        let sys = System::new(spec(true), &[&A, &B]).unwrap();
        let r = sys.evaluate(&[1.0]);
        assert!(matches!(r.status, EvalStatus::SccSolverDiverged | EvalStatus::NonFiniteNumeric));
    }

    #[test]
    fn optimizer_finds_constrained_maximum() {
        let sys = System::new(spec(false), &[&A, &B]).unwrap();
        let out = handle(&sys, &json!({"cmd": "optimize", "seed": 7, "population": 16, "generations": 10})).unwrap();
        let best = out["pareto"][0]["objectives"]["zmax"].as_f64().unwrap();
        assert!((best - 9.0).abs() < 1e-3, "{out}"); // ylim: 2x <= 16 -> x <= 8, z = x + 1
    }
}
