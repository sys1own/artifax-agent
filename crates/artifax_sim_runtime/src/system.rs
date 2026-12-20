//! Composed-system evaluation: BLT block execution, SCC tear closure, index-1 DAE stepping and the Runtime Validity
//! Monitor. Generated simulators provide only `ComponentDef`s (pure functions over a local variable vector) and the
//! system JSON; every solver lives here, precompiled once.

use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};

use crate::ode::{rk4, OdeFailure};
use crate::scc_solver::{fd_jacobian, solve, Lu, NewtonParams, SolveFailure};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Kind {
    Algebraic,
    Implicit,
    Ode,
}

#[derive(Clone, Copy, Debug)]
pub struct InputDecl {
    pub name: &'static str,
    pub var: usize,
    pub lo: f64,
    pub hi: f64,
    pub default: f64,
}

#[derive(Clone, Copy, Debug)]
pub struct UnknownDecl {
    pub name: &'static str,
    pub var: usize,
    pub lo: f64,
    pub hi: f64,
}

#[derive(Clone, Copy, Debug)]
pub struct StateDecl {
    pub name: &'static str,
    pub var: usize,
    pub initial: f64,
}

/// A compiled certified component: a local variable vector plus three pure kernels.
pub struct ComponentDef {
    pub id: &'static str,
    pub kind: Kind,
    pub vars: &'static [&'static str],
    pub inputs: &'static [InputDecl],
    pub unknowns: &'static [UnknownDecl],
    pub states: &'static [StateDecl],
    pub time_var: Option<usize>,
    pub t_start: f64,
    pub t_end: f64,
    pub steps: usize,
    pub residual: fn(&[f64], &mut [f64]),
    pub rates: fn(&[f64], &mut [f64]),
    pub assign: fn(&mut [f64]),
}

impl ComponentDef {
    pub fn var(&self, name: &str) -> Option<usize> {
        self.vars.iter().position(|v| *v == name)
    }
}

pub fn noop_residual(_v: &[f64], _out: &mut [f64]) {}
pub fn noop_rates(_v: &[f64], _out: &mut [f64]) {}
pub fn noop_assign(_v: &mut [f64]) {}

// ------------------------------------------------------------------------------------------- system JSON
#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct DesignVar {
    pub name: String,
    pub lo: f64,
    pub hi: f64,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct Wire {
    pub src_c: String,
    pub src_p: String,
    pub dst_c: String,
    pub dst_p: String,
    #[serde(default = "one")]
    pub scale: f64,
    #[serde(default)]
    pub offset: f64,
    #[serde(default)]
    pub torn: bool,
}

fn one() -> f64 {
    1.0
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct Block {
    pub ids: Vec<String>,
    pub strategy: String,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct Objective {
    pub id: String,
    pub src_c: String,
    pub src_p: String,
    pub direction: String,
    #[serde(default)]
    pub hv_ref: Option<f64>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct Constraint {
    pub id: String,
    pub src_c: String,
    pub src_p: String,
    pub comparator: String,
    pub threshold: f64,
    /// Symbolic right-hand side (SystemConstraintSpec v2): the `rhs_p` port of the synthetic kernel `rhs_c`
    /// replaces `threshold` when present.
    #[serde(default)]
    pub rhs_c: Option<String>,
    #[serde(default)]
    pub rhs_p: Option<String>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct SystemSpec {
    pub model_digest: String,
    pub design_vars: Vec<DesignVar>,
    pub constants: BTreeMap<String, f64>,
    pub wires: Vec<Wire>,
    pub blocks: Vec<Block>,
    pub objectives: Vec<Objective>,
    pub constraints: Vec<Constraint>,
}

// ---------------------------------------------------------------------------------------------- results
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
pub enum EvalStatus {
    CertifiedInDomain,
    UnverifiedExtrapolation,
    NonFiniteNumeric,
    SccSolverDiverged,
    UnsupportedHighIndexDae,
}

#[derive(Clone, Debug, Serialize)]
pub struct DomainViolation {
    pub component_id: String,
    pub port_name: String,
    pub observed: f64,
    pub certified_lo: f64,
    pub certified_hi: f64,
    pub signed_margin: f64,
}

#[derive(Clone, Debug, Serialize)]
pub struct PointResult {
    pub status: EvalStatus,
    pub design: BTreeMap<String, f64>,
    pub objectives: BTreeMap<String, f64>,
    pub constraints: BTreeMap<String, f64>,
    pub slacks: BTreeMap<String, f64>,
    /// Effective right-hand side of every hard constraint (the scalar threshold or the evaluated symbolic rhs).
    pub thresholds: BTreeMap<String, f64>,
    pub ports: BTreeMap<String, f64>,
    pub violations: Vec<DomainViolation>,
    /// Locked design-variable names whose probe coordinate is outside the sealed design box (omitted when empty).
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub out_of_bounds: Vec<String>,
    pub min_margin: f64,
}

#[derive(Clone, Copy, Debug)]
enum Fail {
    Diverged,
    HighIndex,
    NonFinite,
}

/// True when the central-difference Jacobian of `f` at `x` factors and its 1-norm condition is below the threshold.
pub fn jacobian_is_regular<F: FnMut(&[f64]) -> Vec<f64>>(f: &mut F, x: &[f64], p: &NewtonParams) -> bool {
    let fx = f(x);
    let jac = fd_jacobian(f, x, &fx);
    match Lu::factor(jac.clone(), x.len()) {
        Some(lu) => lu.cond1(&jac) <= p.max_cond_threshold,
        None => false,
    }
}

/// Signed normalized margin of `v` in [lo, hi]: min(v - lo, hi - v) / (hi - lo); negative outside the box.
pub fn signed_margin(v: f64, lo: f64, hi: f64) -> f64 {
    let w = if hi > lo { hi - lo } else { 1.0 };
    ((v - lo).min(hi - v)) / w
}

fn json_f(v: f64) -> f64 {
    v
}

pub struct System<'a> {
    pub spec: SystemSpec,
    pub comps: BTreeMap<String, &'a ComponentDef>,
    pub params: NewtonParams,
}

type Vars = BTreeMap<String, Vec<f64>>;

impl<'a> System<'a> {
    pub fn new(spec: SystemSpec, defs: &[&'a ComponentDef]) -> Result<Self, String> {
        let comps: BTreeMap<String, &ComponentDef> = defs.iter().map(|d| (d.id.to_string(), *d)).collect();
        for w in &spec.wires {
            for (c, p) in [(&w.src_c, &w.src_p), (&w.dst_c, &w.dst_p)] {
                if !c.starts_with('$') {
                    let d = comps.get(c).ok_or_else(|| format!("unknown component {c}"))?;
                    if d.var(p).is_none() {
                        return Err(format!("unknown port {c}.{p}"));
                    }
                }
            }
        }
        for b in &spec.blocks {
            for id in &b.ids {
                if !comps.contains_key(id) {
                    return Err(format!("block references unknown component {id}"));
                }
            }
        }
        Ok(System { spec, comps, params: NewtonParams::default() })
    }

    fn source_value(&self, w: &Wire, x: &BTreeMap<String, f64>, vars: &Vars) -> f64 {
        let raw = match w.src_c.as_str() {
            "$DESIGN_VAR" => *x.get(&w.src_p).unwrap_or(&f64::NAN),
            "$GLOBAL_CONST" => *self.spec.constants.get(&w.src_p).unwrap_or(&f64::NAN),
            c => {
                let d = self.comps[c];
                vars[c][d.var(&w.src_p).unwrap()]
            }
        };
        w.scale * raw + w.offset
    }

    fn bind_inputs(&self, cid: &str, x: &BTreeMap<String, f64>, vars: &mut Vars, skip_torn: bool) {
        for w in &self.spec.wires {
            if w.dst_c == cid && !(skip_torn && w.torn) {
                let v = self.source_value(w, x, vars);
                let idx = self.comps[cid].var(&w.dst_p).unwrap();
                vars.get_mut(cid).unwrap()[idx] = v;
            }
        }
    }

    /// Evaluate one component in place. In `dae_stage` mode an ODE component exposes its current states instead of
    /// integrating (its states are driven by the enclosing coupled integrator).
    fn eval_component(&self, cid: &str, vars: &mut Vars, dae_stage: bool) -> Result<(), Fail> {
        let d = self.comps[cid];
        let v = vars.get_mut(cid).unwrap();
        match d.kind {
            Kind::Algebraic => (d.assign)(v),
            Kind::Implicit => {
                let n = d.unknowns.len();
                let x0: Vec<f64> = d.unknowns.iter().map(|u| 0.5 * (u.lo + u.hi)).collect();
                let base = v.clone();
                let mut f = |u: &[f64]| {
                    let mut w = base.clone();
                    for (k, decl) in d.unknowns.iter().enumerate() {
                        w[decl.var] = u[k];
                    }
                    let mut r = vec![0.0; n];
                    (d.residual)(&w, &mut r);
                    r
                };
                let rep = solve(&mut f, &x0, &self.params).map_err(|e| match e {
                    SolveFailure::NonFinite => Fail::NonFinite,
                    _ => Fail::Diverged,
                })?;
                for (k, decl) in d.unknowns.iter().enumerate() {
                    v[decl.var] = rep.x[k];
                }
                (d.assign)(v);
            }
            Kind::Ode => {
                if !dae_stage {
                    let y0: Vec<f64> = d.states.iter().map(|s| s.initial).collect();
                    let base = v.clone();
                    let mut rhs = |t: f64, y: &[f64]| -> Result<Vec<f64>, OdeFailure> {
                        let mut w = base.clone();
                        for (k, s) in d.states.iter().enumerate() {
                            w[s.var] = y[k];
                        }
                        if let Some(tv) = d.time_var {
                            w[tv] = t;
                        }
                        let mut r = vec![0.0; d.states.len()];
                        (d.rates)(&w, &mut r);
                        Ok(r)
                    };
                    let y = rk4(&mut rhs, d.t_start, d.t_end, &y0, d.steps).map_err(|_| Fail::NonFinite)?;
                    for (k, s) in d.states.iter().enumerate() {
                        v[s.var] = y[k];
                    }
                    if let Some(tv) = d.time_var {
                        v[tv] = d.t_end;
                    }
                }
                (d.assign)(v);
            }
        }
        Ok(())
    }

    /// One pass of a cyclic block for given tear values; returns the updated torn-source values (mapped).
    fn tear_pass(&self, ids: &[String], torn: &[&Wire], y: &[f64], x: &BTreeMap<String, f64>, vars: &mut Vars,
                 dae_stage: bool) -> Result<Vec<f64>, Fail> {
        for (k, w) in torn.iter().enumerate() {
            let idx = self.comps[&w.dst_c].var(&w.dst_p).unwrap();
            vars.get_mut(&w.dst_c).unwrap()[idx] = y[k];
        }
        for cid in ids {
            self.bind_inputs(cid, x, vars, true);
            self.eval_component(cid, vars, dae_stage)?;
        }
        Ok(torn.iter().map(|w| self.source_value(w, x, vars)).collect())
    }

    fn close_block(&self, ids: &[String], x: &BTreeMap<String, f64>, vars: &mut Vars, dae_stage: bool,
                   singular_is_high_index: bool) -> Result<(), Fail> {
        let torn: Vec<&Wire> = self.spec.wires.iter().filter(|w| w.torn && ids.contains(&w.dst_c)).collect();
        if torn.is_empty() {
            for cid in ids {
                self.bind_inputs(cid, x, vars, false);
                self.eval_component(cid, vars, dae_stage)?;
            }
            return Ok(());
        }
        let y0: Vec<f64> = torn
            .iter()
            .map(|w| {
                let d = self.comps[&w.dst_c];
                d.inputs
                    .iter()
                    .find(|i| i.name == w.dst_p)
                    .map(|i| if i.lo.is_finite() && i.hi.is_finite() { 0.5 * (i.lo + i.hi) } else { 1.0 })
                    .unwrap_or(1.0)
            })
            .collect();
        let mut scratch = vars.clone();
        let mut inner_fail: Option<Fail> = None;
        let mut f = |y: &[f64]| -> Vec<f64> {
            match self.tear_pass(ids, &torn, y, x, &mut scratch, dae_stage) {
                Ok(g) => g.iter().zip(y).map(|(a, b)| a - b).collect(),
                Err(e) => {
                    inner_fail = Some(e);
                    vec![f64::NAN; y.len()]
                }
            }
        };
        let rep = solve(&mut f, &y0, &self.params);
        let rep = match rep {
            Ok(r) => r,
            Err(SolveFailure::Singular) if singular_is_high_index => return Err(Fail::HighIndex),
            Err(_) => return Err(inner_fail.unwrap_or(Fail::Diverged)),
        };
        if singular_is_high_index && !jacobian_is_regular(&mut f, &rep.x, &self.params) {
            // index-1 requires a regular algebraic Jacobian at the solution, even when the residual vanished at once
            return Err(Fail::HighIndex);
        }
        self.tear_pass(ids, &torn, &rep.x, x, vars, dae_stage)?;
        Ok(())
    }

    fn coupled_dae(&self, ids: &[String], x: &BTreeMap<String, f64>, vars: &mut Vars) -> Result<(), Fail> {
        let odes: Vec<&ComponentDef> = ids.iter().map(|i| self.comps[i]).filter(|d| d.kind == Kind::Ode).collect();
        let (t0, t1, steps) = (odes[0].t_start, odes[0].t_end, odes[0].steps);
        if odes.iter().any(|d| d.t_start != t0 || d.t_end != t1 || d.steps != steps) {
            return Err(Fail::HighIndex);
        }
        let y0: Vec<f64> = odes.iter().flat_map(|d| d.states.iter().map(|s| s.initial)).collect();
        let mut stage_vars = vars.clone();
        let mut fail: Option<Fail> = None;
        let set_states = |vs: &mut Vars, t: f64, y: &[f64]| {
            let mut k = 0;
            for d in &odes {
                let v = vs.get_mut(d.id).unwrap();
                for s in d.states {
                    v[s.var] = y[k];
                    k += 1;
                }
                if let Some(tv) = d.time_var {
                    v[tv] = t;
                }
            }
        };
        let mut rhs = |t: f64, y: &[f64]| -> Result<Vec<f64>, OdeFailure> {
            set_states(&mut stage_vars, t, y);
            if let Err(e) = self.close_block(ids, x, &mut stage_vars, true, true) {
                fail = Some(e);
                return Err(OdeFailure::AlgebraicClosure);
            }
            let mut out = Vec::with_capacity(y.len());
            for d in &odes {
                let mut r = vec![0.0; d.states.len()];
                (d.rates)(&stage_vars[d.id], &mut r);
                out.extend(r);
            }
            Ok(out)
        };
        let y = rk4(&mut rhs, t0, t1, &y0, steps).map_err(|_| fail.unwrap_or(Fail::NonFinite))?;
        set_states(vars, t1, &y);
        self.close_block(ids, x, vars, true, true)
    }

    pub fn evaluate(&self, design: &[f64]) -> PointResult {
        let x: BTreeMap<String, f64> =
            self.spec.design_vars.iter().zip(design).map(|(d, v)| (d.name.clone(), *v)).collect();
        let mut vars: Vars = BTreeMap::new();
        for (id, d) in &self.comps {
            let mut v = vec![f64::NAN; d.vars.len()];
            for i in d.inputs {
                if i.default.is_finite() {
                    v[i.var] = i.default;
                }
            }
            vars.insert(id.clone(), v);
        }
        let mut failure: Option<Fail> = None;
        for b in &self.spec.blocks {
            let r = match b.strategy.as_str() {
                "SEQUENTIAL_EVAL" => {
                    let mut r = Ok(());
                    for cid in &b.ids {
                        self.bind_inputs(cid, &x, &mut vars, false);
                        r = self.eval_component(cid, &mut vars, false);
                        if r.is_err() {
                            break;
                        }
                    }
                    r
                }
                "COUPLED_ODE_DAE" => self.coupled_dae(&b.ids, &x, &mut vars),
                _ => {
                    let only_implicit = b.ids.len() == 1 && !self.spec.wires.iter().any(|w| w.torn && w.dst_c == b.ids[0]);
                    if only_implicit {
                        self.bind_inputs(&b.ids[0], &x, &mut vars, false);
                        self.eval_component(&b.ids[0], &mut vars, false)
                    } else {
                        self.close_block(&b.ids, &x, &mut vars, false, false)
                    }
                }
            };
            if let Err(e) = r {
                failure = Some(e);
                break;
            }
        }
        self.collect(x, &vars, failure)
    }

    fn collect(&self, x: BTreeMap<String, f64>, vars: &Vars, failure: Option<Fail>) -> PointResult {
        let mut ports = BTreeMap::new();
        let mut violations = Vec::new();
        let mut min_margin = f64::INFINITY;
        let mut nonfinite = false;
        for (id, d) in &self.comps {
            let v = &vars[id];
            for (k, name) in d.vars.iter().enumerate() {
                if Some(k) == d.time_var {
                    continue;
                }
                ports.insert(format!("{id}.{name}"), json_f(v[k]));
                if !v[k].is_finite() {
                    nonfinite = true;
                }
            }
            let bounded = d.inputs.iter().map(|i| (i.name, i.var, i.lo, i.hi))
                .chain(d.unknowns.iter().map(|u| (u.name, u.var, u.lo, u.hi)));
            for (name, var, lo, hi) in bounded {
                if !(lo.is_finite() && hi.is_finite()) {
                    continue;
                }
                let m = signed_margin(v[var], lo, hi);
                if m.is_nan() {
                    continue;
                }
                min_margin = min_margin.min(m);
                if m < 0.0 {
                    violations.push(DomainViolation { component_id: id.clone(), port_name: name.to_string(),
                        observed: v[var], certified_lo: lo, certified_hi: hi, signed_margin: m });
                }
            }
        }
        let get = |c: &str, p: &str| {
            if c == "$DESIGN_VAR" {
                x.get(p).copied().unwrap_or(f64::NAN)
            } else {
                ports.get(&format!("{c}.{p}")).copied().unwrap_or(f64::NAN)
            }
        };
        let mut objectives = BTreeMap::new();
        for o in &self.spec.objectives {
            objectives.insert(o.id.clone(), get(&o.src_c, &o.src_p));
        }
        let mut constraints = BTreeMap::new();
        let mut slacks = BTreeMap::new();
        let mut thresholds = BTreeMap::new();
        for c in &self.spec.constraints {
            let v = get(&c.src_c, &c.src_p);
            constraints.insert(c.id.clone(), v);
            let rhs = match (&c.rhs_c, &c.rhs_p) {
                (Some(rc), Some(rp)) => get(rc, rp),
                _ => c.threshold,
            };
            // uniform slack: lhs - rhs >= 0 for >=, > ; rhs - lhs >= 0 for <=, <
            let s = if c.comparator.starts_with('<') { rhs - v } else { v - rhs };
            slacks.insert(c.id.clone(), s);
            thresholds.insert(c.id.clone(), rhs);
        }
        if objectives.values().chain(constraints.values()).chain(thresholds.values()).any(|v| !v.is_finite()) {
            nonfinite = true;
        }
        let status = match failure {
            Some(Fail::Diverged) => EvalStatus::SccSolverDiverged,
            Some(Fail::HighIndex) => EvalStatus::UnsupportedHighIndexDae,
            Some(Fail::NonFinite) => EvalStatus::NonFiniteNumeric,
            None if nonfinite => EvalStatus::NonFiniteNumeric,
            None if !violations.is_empty() => EvalStatus::UnverifiedExtrapolation,
            None => EvalStatus::CertifiedInDomain,
        };
        let out_of_bounds: Vec<String> = self.spec.design_vars.iter()
            .filter(|d| x.get(&d.name).is_some_and(|v| *v < d.lo || *v > d.hi))
            .map(|d| d.name.clone())
            .collect();
        PointResult { status, design: x, objectives, constraints, slacks, thresholds, ports, violations, out_of_bounds,
                      min_margin: if min_margin.is_finite() { min_margin } else { 1.0 } }
    }

    pub fn bounds(&self) -> (Vec<f64>, Vec<f64>) {
        (self.spec.design_vars.iter().map(|d| d.lo).collect(), self.spec.design_vars.iter().map(|d| d.hi).collect())
    }

    /// Minimisation-form objective vector and total violation (constraint slack deficits + domain margin deficits).
    pub fn penalized(&self, r: &PointResult) -> (Vec<f64>, f64) {
        let f: Vec<f64> = self
            .spec
            .objectives
            .iter()
            .map(|o| {
                let v = r.objectives[&o.id];
                if o.direction == "MAXIMIZE" { -v } else { v }
            })
            .collect();
        let cv = match r.status {
            EvalStatus::CertifiedInDomain | EvalStatus::UnverifiedExtrapolation => {
                let mut cv = 0.0;
                for c in &self.spec.constraints {
                    let s = r.slacks[&c.id];
                    let scale = r.thresholds.get(&c.id).copied().filter(|t| t.is_finite()).unwrap_or(c.threshold).abs().max(1.0);
                    if s < 0.0 || (s == 0.0 && (c.comparator == "<" || c.comparator == ">")) {
                        cv += (-s).max(1e-300) / scale;
                    }
                }
                for v in &r.violations {
                    cv += -v.signed_margin;
                }
                cv
            }
            _ => f64::INFINITY,
        };
        (f, cv)
    }
}
