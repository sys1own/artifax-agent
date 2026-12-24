//! Deterministic design-space exploration: SplitMix64, Latin hypercube, constrained NSGA-II, Nelder-Mead, projected
//! L-BFGS and exact dominated hypervolume (dimension-swept; closed form in 2-D). All objectives are in minimisation form.

/// SplitMix64 (Steele, Lea, Flood 2014): the only random source; identical sequences on every platform.
#[derive(Clone, Debug)]
pub struct SplitMix64(pub u64);

impl SplitMix64 {
    pub fn next_u64(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9E37_79B9_7F4A_7C15);
        let mut z = self.0;
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        z ^ (z >> 31)
    }
    /// Uniform in [0, 1) with 53 random bits.
    pub fn next_f64(&mut self) -> f64 {
        (self.next_u64() >> 11) as f64 * (1.0 / 9007199254740992.0)
    }
    pub fn below(&mut self, n: usize) -> usize {
        (self.next_f64() * n as f64) as usize % n.max(1)
    }
}

/// Latin hypercube sample of `n` points in the box [lo, hi].
pub fn latin_hypercube(rng: &mut SplitMix64, lo: &[f64], hi: &[f64], n: usize) -> Vec<Vec<f64>> {
    let d = lo.len();
    let mut pts = vec![vec![0.0; d]; n];
    for j in 0..d {
        let mut perm: Vec<usize> = (0..n).collect();
        for i in (1..n).rev() {
            let k = rng.below(i + 1);
            perm.swap(i, k);
        }
        for i in 0..n {
            let u = (perm[i] as f64 + rng.next_f64()) / n as f64;
            pts[i][j] = lo[j] + u * (hi[j] - lo[j]);
        }
    }
    pts
}

#[derive(Clone, Debug)]
pub struct Evaluated {
    pub x: Vec<f64>,
    pub f: Vec<f64>, // minimisation form
    pub cv: f64,     // total constraint + domain violation (0 = feasible and certified)
    pub rank: usize,
    pub crowd: f64,
}

/// Constrained domination (Deb): feasible beats infeasible; two infeasible compare by violation.
pub fn dominates(a: &Evaluated, b: &Evaluated) -> bool {
    if a.cv == 0.0 && b.cv > 0.0 {
        return true;
    }
    if a.cv > 0.0 && b.cv > 0.0 {
        return a.cv < b.cv;
    }
    if a.cv > 0.0 {
        return false;
    }
    let mut strictly = false;
    for (x, y) in a.f.iter().zip(&b.f) {
        if x > y {
            return false;
        }
        if x < y {
            strictly = true;
        }
    }
    strictly
}

pub fn non_dominated_sort(pop: &mut [Evaluated]) -> Vec<Vec<usize>> {
    let n = pop.len();
    let mut dominated_by = vec![0usize; n];
    let mut dominates_list = vec![Vec::new(); n];
    for i in 0..n {
        for j in 0..n {
            if i != j && dominates(&pop[i], &pop[j]) {
                dominates_list[i].push(j);
            } else if i != j && dominates(&pop[j], &pop[i]) {
                dominated_by[i] += 1;
            }
        }
    }
    let mut fronts: Vec<Vec<usize>> = vec![(0..n).filter(|&i| dominated_by[i] == 0).collect()];
    let mut k = 0;
    while !fronts[k].is_empty() {
        let mut next = Vec::new();
        for &i in &fronts[k] {
            pop[i].rank = k;
            for &j in &dominates_list[i] {
                dominated_by[j] -= 1;
                if dominated_by[j] == 0 {
                    next.push(j);
                }
            }
        }
        next.sort_unstable();
        k += 1;
        fronts.push(next);
    }
    fronts.pop();
    fronts
}

fn crowding(pop: &mut [Evaluated], front: &[usize]) {
    let m = pop.first().map(|e| e.f.len()).unwrap_or(0);
    for &i in front {
        pop[i].crowd = 0.0;
    }
    if front.len() <= 2 {
        for &i in front {
            pop[i].crowd = f64::INFINITY;
        }
        return;
    }
    for k in 0..m {
        let mut idx = front.to_vec();
        idx.sort_by(|&a, &b| {
            pop[a].f[k]
                .partial_cmp(&pop[b].f[k])
                .unwrap_or(std::cmp::Ordering::Equal)
                .then(a.cmp(&b))
        });
        let lo = pop[idx[0]].f[k];
        let hi = pop[idx[idx.len() - 1]].f[k];
        pop[idx[0]].crowd = f64::INFINITY;
        pop[idx[idx.len() - 1]].crowd = f64::INFINITY;
        if hi > lo {
            for w in 1..idx.len() - 1 {
                pop[idx[w]].crowd += (pop[idx[w + 1]].f[k] - pop[idx[w - 1]].f[k]) / (hi - lo);
            }
        }
    }
}

fn better(a: &Evaluated, b: &Evaluated) -> bool {
    a.rank < b.rank || (a.rank == b.rank && a.crowd > b.crowd)
}

/// Constrained NSGA-II with SBX crossover (eta_c = 15) and polynomial mutation (eta_m = 20).
pub fn nsga2<F: FnMut(&[f64]) -> (Vec<f64>, f64)>(
    eval: &mut F,
    lo: &[f64],
    hi: &[f64],
    pop_size: usize,
    generations: usize,
    seed: u64,
) -> Vec<Evaluated> {
    nsga2_seeded(eval, lo, hi, pop_size, generations, seed, &[])
}

/// NSGA-II whose initial population starts with `seeds` (clamped into the box) and is completed by a Latin hypercube.
pub fn nsga2_seeded<F: FnMut(&[f64]) -> (Vec<f64>, f64)>(
    eval: &mut F,
    lo: &[f64],
    hi: &[f64],
    pop_size: usize,
    generations: usize,
    seed: u64,
    seeds: &[Vec<f64>],
) -> Vec<Evaluated> {
    let d = lo.len();
    let n = (pop_size.max(4) + 1) / 2 * 2;
    let mut rng = SplitMix64(seed);
    let mk = |x: Vec<f64>, e: &mut F| {
        let (f, cv) = e(&x);
        let cv = if f.iter().any(|v| !v.is_finite()) || cv.is_nan() {
            f64::INFINITY
        } else {
            cv
        };
        Evaluated {
            x,
            f,
            cv,
            rank: 0,
            crowd: 0.0,
        }
    };
    let mut init: Vec<Vec<f64>> = seeds
        .iter()
        .take(n / 2)
        .map(|s| {
            s.iter()
                .enumerate()
                .map(|(j, v)| v.clamp(lo[j], hi[j]))
                .collect()
        })
        .collect();
    let rest = n - init.len();
    init.extend(latin_hypercube(&mut rng, lo, hi, rest));
    let mut pop: Vec<Evaluated> = init.into_iter().map(|x| mk(x, eval)).collect();
    for front in non_dominated_sort(&mut pop) {
        crowding(&mut pop, &front);
    }
    for _ in 0..generations {
        let mut kids: Vec<Evaluated> = Vec::with_capacity(n);
        while kids.len() < n {
            let pick = |rng: &mut SplitMix64, pop: &[Evaluated]| {
                let a = rng.below(pop.len());
                let b = rng.below(pop.len());
                if better(&pop[a], &pop[b]) {
                    a
                } else {
                    b
                }
            };
            let p1 = pick(&mut rng, &pop);
            let p2 = pick(&mut rng, &pop);
            let (mut c1, mut c2) = (pop[p1].x.clone(), pop[p2].x.clone());
            if rng.next_f64() < 0.9 {
                for j in 0..d {
                    if rng.next_f64() < 0.5 && (c1[j] - c2[j]).abs() > 1e-14 {
                        let u = rng.next_f64();
                        let beta = if u <= 0.5 {
                            libm::pow(2.0 * u, 1.0 / 16.0)
                        } else {
                            libm::pow(1.0 / (2.0 * (1.0 - u)), 1.0 / 16.0)
                        };
                        let (a, b) = (c1[j], c2[j]);
                        c1[j] = (0.5 * ((1.0 + beta) * a + (1.0 - beta) * b)).clamp(lo[j], hi[j]);
                        c2[j] = (0.5 * ((1.0 - beta) * a + (1.0 + beta) * b)).clamp(lo[j], hi[j]);
                    }
                }
            }
            for c in [&mut c1, &mut c2] {
                for j in 0..d {
                    if rng.next_f64() < 1.0 / d as f64 {
                        let u = rng.next_f64();
                        let delta = if u < 0.5 {
                            libm::pow(2.0 * u, 1.0 / 21.0) - 1.0
                        } else {
                            1.0 - libm::pow(2.0 * (1.0 - u), 1.0 / 21.0)
                        };
                        c[j] = (c[j] + delta * (hi[j] - lo[j])).clamp(lo[j], hi[j]);
                    }
                }
            }
            kids.push(mk(c1, eval));
            if kids.len() < n {
                kids.push(mk(c2, eval));
            }
        }
        pop.extend(kids);
        let fronts = non_dominated_sort(&mut pop);
        let mut next: Vec<Evaluated> = Vec::with_capacity(n);
        for front in fronts {
            crowding(&mut pop, &front);
            if next.len() + front.len() <= n {
                next.extend(front.iter().map(|&i| pop[i].clone()));
            } else {
                let mut f = front.clone();
                f.sort_by(|&a, &b| {
                    pop[b]
                        .crowd
                        .partial_cmp(&pop[a].crowd)
                        .unwrap_or(std::cmp::Ordering::Equal)
                        .then(a.cmp(&b))
                });
                next.extend(f.iter().take(n - next.len()).map(|&i| pop[i].clone()));
                break;
            }
        }
        pop = next;
        for front in non_dominated_sort(&mut pop) {
            crowding(&mut pop, &front);
        }
    }
    pop
}

/// Box centre, the all-low / all-high corners and (for up to 4 variables) every other corner: the extremes of a
/// smooth monotone trade-off sit on the box boundary, where an unseeded random population rarely lands.
pub fn boundary_seeds(lo: &[f64], hi: &[f64]) -> Vec<Vec<f64>> {
    let d = lo.len();
    let mut out: Vec<Vec<f64>> = vec![lo.iter().zip(hi).map(|(l, h)| 0.5 * (l + h)).collect()];
    if d == 0 {
        return out;
    }
    if d <= 4 {
        for mask in 0..(1usize << d) {
            out.push(
                (0..d)
                    .map(|j| if mask >> j & 1 == 1 { hi[j] } else { lo[j] })
                    .collect(),
            );
        }
    } else {
        out.push(lo.to_vec());
        out.push(hi.to_vec());
        for j in 0..d {
            let mut a: Vec<f64> = lo.iter().zip(hi).map(|(l, h)| 0.5 * (l + h)).collect();
            let mut b = a.clone();
            a[j] = lo[j];
            b[j] = hi[j];
            out.push(a);
            out.push(b);
        }
    }
    out
}

/// Deterministic diagnostics for the multi-objective post-NSGA polish.
#[derive(Clone, Debug, Default)]
pub struct PolishDiagnostics {
    pub anchors_polished: bool,
    pub polish_improved_endpoints: bool,
    pub anchor_values: Vec<f64>,
    pub anchor_designs: Vec<Vec<f64>>,
    pub anchor_objectives: Vec<usize>,
    pub endpoint_verified: bool,
    pub polished_points: usize,
    pub nsga_evaluations: usize,
    pub anchor_evaluations: usize,
    pub endpoint_verification_evaluations: usize,
    pub continuation_evaluations: usize,
}

/// Population plus diagnostics. The population itself remains the archival union used by historical callers.
pub struct PolishedOptimization {
    pub population: Vec<Evaluated>,
    pub polish: PolishDiagnostics,
}

fn positive_spanning_directions(d: usize) -> Vec<Vec<f64>> {
    let mut out: Vec<Vec<f64>> = Vec::new();
    for j in 0..d {
        for sign in [-1.0, 1.0] {
            let mut v = vec![0.0; d];
            v[j] = sign;
            out.push(v);
        }
    }
    if d <= 5 {
        // Pairwise directions at several aspect ratios are essential on curved constraint ridges: the tangent is
        // almost never exactly the 45-degree normalized diagonal, and a steeper/shallower deterministic probe is what
        // keeps the next point inside the feasible side while the objective improves.
        for a in 0..d {
            for b in (a + 1)..d {
                for sa in [-1.0, 1.0] {
                    for sb in [-1.0, 1.0] {
                        for ratio in [0.5, 1.0, 2.0] {
                            let mut v = vec![0.0; d];
                            v[a] = sa;
                            v[b] = sb * ratio;
                            out.push(v);
                        }
                    }
                }
            }
        }
        // Constraint intersections in three or more variables often require simultaneous motion with unequal
        // coordinate ratios. Add a deterministic low-discrepancy direction lattice; unlike fixed 45-degree diagonals,
        // it contains dense aspect-ratio combinations while remaining reproducible across platforms.
        if d >= 3 {
            let phi = [
                1.618033988749895f64,
                1.324717957244746f64,
                1.2207440846057595f64,
                1.1673039782614187f64,
                1.1347241384015195f64,
            ];
            for i in 1..=32usize {
                let mut v = vec![0.0; d];
                for j in 0..d {
                    let z = (i as f64) * phi[j % phi.len()];
                    let frac = z - z.floor();
                    v[j] = 2.0 * frac - 1.0;
                }
                out.push(v);
            }
        }
    }
    out
}

/// Strictly feasible deterministic multi-directional pattern search in normalized box coordinates.
/// It never accepts a constraint-violating iterate, so polished endpoints are exact hard-constraint feasible.
fn feasible_pattern_search<F, S>(
    eval: &mut F,
    scalar: &S,
    x0: &[f64],
    lo: &[f64],
    hi: &[f64],
    max_evals: usize,
) -> Option<(Evaluated, bool)>
where
    F: FnMut(&[f64]) -> (Vec<f64>, f64),
    S: Fn(&[f64]) -> f64,
{
    let d = x0.len();
    if d == 0 || lo.len() != d || hi.len() != d {
        return None;
    }
    let to_unit = |x: &[f64]| -> Vec<f64> {
        (0..d)
            .map(|j| ((x[j] - lo[j]) / (hi[j] - lo[j]).max(1e-300)).clamp(0.0, 1.0))
            .collect()
    };
    let from_unit = |u: &[f64]| -> Vec<f64> {
        (0..d)
            .map(|j| lo[j] + u[j].clamp(0.0, 1.0) * (hi[j] - lo[j]))
            .collect()
    };
    let eval_point = |x: &[f64], eval: &mut F| -> Option<(Evaluated, f64)> {
        let (f, cv) = eval(x);
        if f.iter().all(|v| v.is_finite()) && cv.is_finite() {
            let sc = scalar(&f);
            if sc.is_finite() {
                return Some((
                    Evaluated {
                        x: x.to_vec(),
                        f,
                        cv,
                        rank: 0,
                        crowd: 0.0,
                    },
                    sc,
                ));
            }
        }
        None
    };
    let (f0, cv0) = eval(x0);
    if cv0 != 0.0 || f0.iter().any(|v| !v.is_finite()) {
        return None;
    }
    let mut best = Evaluated {
        x: x0.to_vec(),
        f: f0,
        cv: cv0,
        rank: 0,
        crowd: 0.0,
    };
    let mut best_s = scalar(&best.f);
    if !best_s.is_finite() {
        return None;
    }
    let dirs = positive_spanning_directions(d);
    let mut evals = 1usize;
    let mut step = 0.06f64;
    let mut verified = true;
    while evals < max_evals && step > 2e-8 {
        let ub = to_unit(&best.x);
        let mut candidate: Option<(Evaluated, f64)> = None;
        let mut infeasible_probe: Option<(Vec<f64>, f64)> = None;
        for dir in &dirs {
            if evals >= max_evals {
                verified = false;
                break;
            }
            let un: Vec<f64> = (0..d).map(|j| ub[j] + step * dir[j]).collect();
            if un.iter().any(|u| *u < -1e-15 || *u > 1.0 + 1e-15) {
                continue;
            }
            let x = from_unit(&un);
            evals += 1;
            if let Some((e, sc)) = eval_point(&x, eval) {
                if sc < best_s - 1e-13 * (1.0 + best_s.abs()) {
                    if e.cv == 0.0 {
                        let better = candidate.as_ref().map(|(_, old)| sc < *old).unwrap_or(true);
                        if better {
                            candidate = Some((e, sc));
                        }
                    } else if e.cv < 0.2 {
                        let better = infeasible_probe
                            .as_ref()
                            .map(|(_, old)| sc < *old)
                            .unwrap_or(true);
                        if better {
                            infeasible_probe = Some((x, sc));
                        }
                    }
                }
            }
        }
        // A curved active constraint can make every exactly feasible probe numerically unavailable even though the
        // tangent direction is objectively improving. Repair only the best such probe to exact feasibility; this keeps
        // the accepted iterate strictly feasible while allowing motion along the constraint manifold.
        if candidate.is_none() {
            if let Some((x, _)) = infeasible_probe {
                if let Some(rep) = repair_feasible(eval, &x, lo, hi, 160) {
                    if let Some((e, sc)) = eval_point(&rep.x, eval) {
                        if e.cv == 0.0 && sc < best_s - 1e-13 * (1.0 + best_s.abs()) {
                            candidate = Some((e, sc));
                        }
                    }
                }
            }
        }
        if let Some((e, sc)) = candidate {
            best = e;
            best_s = sc;
        } else {
            step *= 0.5;
        }
    }
    Some((best, verified))
}

/// Multi-directional pattern search over a continuous exact-penalty landscape. Unlike the strictly feasible search,
/// this can move along a curved active constraint: at small steps the objective gain is first-order while the violation
/// caused by tangent curvature is second-order. Its endpoint is repaired to exact feasibility afterwards.
fn penalty_pattern_search<F, S>(
    eval: &mut F,
    scalar: &S,
    x0: &[f64],
    lo: &[f64],
    hi: &[f64],
    max_evals: usize,
    mu: f64,
) -> Vec<f64>
where
    F: FnMut(&[f64]) -> (Vec<f64>, f64),
    S: Fn(&[f64]) -> f64,
{
    let d = x0.len();
    let to_unit = |x: &[f64]| -> Vec<f64> {
        (0..d)
            .map(|j| ((x[j] - lo[j]) / (hi[j] - lo[j]).max(1e-300)).clamp(0.0, 1.0))
            .collect()
    };
    let from_unit = |u: &[f64]| -> Vec<f64> {
        (0..d)
            .map(|j| lo[j] + u[j].clamp(0.0, 1.0) * (hi[j] - lo[j]))
            .collect()
    };
    let pen = |x: &[f64], eval: &mut F| -> f64 {
        let (f, cv) = eval(x);
        let sc = scalar(&f);
        if f.iter().any(|v| !v.is_finite()) || !cv.is_finite() || !sc.is_finite() {
            f64::INFINITY
        } else {
            sc + mu * (cv + cv * cv)
        }
    };
    let mut best_x = x0.to_vec();
    let mut best_v = pen(&best_x, eval);
    if !best_v.is_finite() {
        return best_x;
    }
    let dirs = positive_spanning_directions(d);
    let mut evals = 1usize;
    let mut step = 0.05f64;
    while evals < max_evals && step > 1e-8 {
        let ub = to_unit(&best_x);
        let mut cand: Option<(Vec<f64>, f64)> = None;
        for dir in &dirs {
            if evals >= max_evals {
                break;
            }
            let un: Vec<f64> = (0..d).map(|j| ub[j] + step * dir[j]).collect();
            if un.iter().any(|u| *u < -1e-15 || *u > 1.0 + 1e-15) {
                continue;
            }
            let x = from_unit(&un);
            evals += 1;
            let v = pen(&x, eval);
            if v < best_v - 1e-13 * (1.0 + best_v.abs())
                && cand.as_ref().map(|(_, old)| v < *old).unwrap_or(true)
            {
                cand = Some((x, v));
            }
        }
        if let Some((x, v)) = cand {
            best_x = x;
            best_v = v;
        } else {
            step *= 0.5;
        }
    }
    best_x
}

/// Repair a nearly feasible penalty iterate by minimizing normalized constraint violation, then return an exact
/// feasible evaluated point when one is reached.
fn repair_feasible<F: FnMut(&[f64]) -> (Vec<f64>, f64)>(
    eval: &mut F,
    x0: &[f64],
    lo: &[f64],
    hi: &[f64],
    repair_iters: usize,
) -> Option<Evaluated> {
    fn exact<F: FnMut(&[f64]) -> (Vec<f64>, f64)>(x: &[f64], eval: &mut F) -> Option<Evaluated> {
        let (f, cv) = eval(x);
        if cv == 0.0 && f.iter().all(|v| v.is_finite()) {
            Some(Evaluated {
                x: x.to_vec(),
                f,
                cv,
                rank: 0,
                crowd: 0.0,
            })
        } else {
            None
        }
    }
    if let Some(e) = exact(x0, eval) {
        return Some(e);
    }
    let scale: Vec<f64> = (0..x0.len()).map(|j| (hi[j] - lo[j]).max(1e-300)).collect();
    let mut cobj = |x: &[f64]| {
        let (_, cv) = eval(x);
        if !cv.is_finite() {
            return f64::INFINITY;
        }
        // Closest-feasible-point repair: constraint violation dominates, while the normalized distance tie-breaker
        // prevents the flat cv=0 region from stopping the simplex far inside the feasible side of an active boundary.
        let dist2: f64 = x
            .iter()
            .zip(x0)
            .zip(&scale)
            .map(|((x, a), h)| ((x - a) / h).powi(2))
            .sum();
        1e6 * (cv + cv * cv) + dist2
    };
    let (xr, _) = nelder_mead(&mut cobj, x0, lo, hi, repair_iters);
    exact(&xr, eval)
}

/// Penalty-augmented Nelder-Mead polish. Objective values are normalized by the caller's scalarization; constraint
/// violations are already normalized by the runtime, which makes one universal escalating penalty schedule meaningful.
fn penalty_polish<F, S>(eval: &mut F, scalar: &S, x0: &[f64], lo: &[f64], hi: &[f64]) -> Vec<f64>
where
    F: FnMut(&[f64]) -> (Vec<f64>, f64),
    S: Fn(&[f64]) -> f64,
{
    let mut x = x0.to_vec();
    for mu in [100.0, 10000.0, 1000000.0] {
        let mut obj = |z: &[f64]| {
            let (f, cv) = eval(z);
            if f.iter().any(|v| !v.is_finite()) || !cv.is_finite() {
                f64::INFINITY
            } else {
                scalar(&f) + mu * (cv + cv * cv)
            }
        };
        let (xn, _) = nelder_mead(&mut obj, &x, lo, hi, 150);
        x = xn;
    }
    x
}

/// Independent fixed-radius local perturbation verification around a completed anchor. Unlike the adaptive polish,
/// every deterministic direction/radius probe is evaluated exactly once; completion therefore means the scan itself
/// finished, not merely that an evaluation budget expired. Only exact feasible relative improvements above 1e-3
/// reject the anchor (smaller improvements are inside the certified numerical tolerance).
fn endpoint_perturbation_check<F, S>(
    eval: &mut F,
    scalar: &S,
    objective_index: usize,
    x0: &[f64],
    lo: &[f64],
    hi: &[f64],
) -> Option<(Evaluated, bool)>
where
    F: FnMut(&[f64]) -> (Vec<f64>, f64),
    S: Fn(&[f64]) -> f64,
{
    let d = x0.len();
    if d == 0 || lo.len() != d || hi.len() != d {
        return None;
    }
    let eval_exact = |x: &[f64], eval: &mut F| -> Option<(Evaluated, f64)> {
        let (f, cv) = eval(x);
        let sc = scalar(&f);
        if cv == 0.0 && sc.is_finite() && f.iter().all(|v| v.is_finite()) {
            Some((
                Evaluated {
                    x: x.to_vec(),
                    f,
                    cv,
                    rank: 0,
                    crowd: 0.0,
                },
                sc,
            ))
        } else {
            None
        }
    };
    let (anchor, _anchor_s) = eval_exact(x0, eval)?;
    let objective_improvement = |before: f64, after: f64| {
        (before - after) / before.abs().max(after.abs()).max(1e-12)
    };
    let span: Vec<f64> = (0..d).map(|j| (hi[j] - lo[j]).max(1e-300)).collect();
    let dirs = positive_spanning_directions(d);
    for radius in [0.02, 0.002, 0.0002] {
        let mut feasible_hit: Option<(Evaluated, f64)> = None;
        let mut repair_hit: Option<(Vec<f64>, f64)> = None;
        for dir in &dirs {
            let mut x = x0.to_vec();
            let mut inside = true;
            for j in 0..d {
                x[j] += radius * dir[j] * span[j];
                if x[j] < lo[j] - 1e-15 || x[j] > hi[j] + 1e-15 {
                    inside = false;
                    break;
                }
            }
            if !inside {
                continue;
            }
            let (f, cv) = eval(&x);
            let sc = scalar(&f);
            if !sc.is_finite() || f.iter().any(|v| !v.is_finite()) || !cv.is_finite() {
                continue;
            }
            let improvement = objective_improvement(anchor.f[objective_index], f[objective_index]);
            if improvement > ENDPOINT_TOL {
                if cv == 0.0 {
                    let e = Evaluated {
                        x: x.clone(),
                        f,
                        cv,
                        rank: 0,
                        crowd: 0.0,
                    };
                    let better = feasible_hit
                        .as_ref()
                        .map(|(_, old)| sc < *old)
                        .unwrap_or(true);
                    if better {
                        feasible_hit = Some((e, sc));
                    }
                } else if cv < 0.2 {
                    let better = repair_hit
                        .as_ref()
                        .map(|(_, old)| sc < *old)
                        .unwrap_or(true);
                    if better {
                        repair_hit = Some((x.clone(), sc));
                    }
                }
            }
        }
        if feasible_hit.is_none() {
            if let Some((x, _)) = repair_hit {
                if let Some(rep) = repair_feasible(eval, &x, lo, hi, 100) {
                    if let Some((e, sc)) = eval_exact(&rep.x, eval) {
                        let improvement = objective_improvement(anchor.f[objective_index], e.f[objective_index]);
                        if improvement > ENDPOINT_TOL {
                            feasible_hit = Some((e, sc));
                        }
                    }
                }
            }
        }
        if let Some((e, _)) = feasible_hit {
            return Some((e, false));
        }
    }
    Some((anchor, true))
}

fn nearest_feasible(archive: &[Evaluated], x: &[f64], lo: &[f64], hi: &[f64]) -> Option<Evaluated> {
    let d = x.len();
    let dist = |e: &Evaluated| -> f64 {
        (0..d)
            .map(|j| {
                let den = (hi[j] - lo[j]).max(1e-300);
                ((e.x[j] - x[j]) / den).powi(2)
            })
            .sum()
    };
    archive
        .iter()
        .filter(|e| e.cv == 0.0)
        .min_by(|a, b| {
            dist(a)
                .partial_cmp(&dist(b))
                .unwrap_or(std::cmp::Ordering::Equal)
        })
        .cloned()
}

/// Bounds for settling the reported endpoints: scan-and-follow repeats, and pattern-search evaluations per repeat as a
/// multiple of one sweep of the direction set (which grows with the dimension).
const ENDPOINT_SETTLE_ROUNDS: usize = 40;
const ENDPOINT_SETTLE_SWEEPS: usize = 8;
const ENDPOINT_CHALLENGE_STARTS: usize = 12;
/// A feasible relative improvement above this rejects an endpoint (smaller ones are inside the certified tolerance).
const ENDPOINT_TOL: f64 = 1e-3;

/// Independent attempt to beat an endpoint: penalty search (which may cross infeasible space) from points spread along
/// the front and from the box probes, each repaired to exact feasibility and refined. Every feasible trial lands in the
/// caller's archive, which is where an improvement is read from.
fn challenge_endpoint<F, S>(
    eval: &mut F,
    scalar: &S,
    archive: &std::cell::RefCell<Vec<Evaluated>>,
    seeds: &[Vec<f64>],
    lo: &[f64],
    hi: &[f64],
) where
    F: FnMut(&[f64]) -> (Vec<f64>, f64),
    S: Fn(&[f64]) -> f64,
{
    let sweep = positive_spanning_directions(lo.len()).len();
    let mut front = pareto_front(&archive.borrow());
    front.sort_by(|a, b| scalar(&a.f).partial_cmp(&scalar(&b.f)).unwrap_or(std::cmp::Ordering::Equal));
    let stride = (front.len() / ENDPOINT_CHALLENGE_STARTS).max(1);
    let mut from: Vec<Vec<f64>> = front.iter().step_by(stride).map(|e| e.x.clone()).collect();
    from.extend(seeds.iter().take(ENDPOINT_CHALLENGE_STARTS).cloned());
    for x in from {
        let rough = penalty_polish(eval, scalar, &x, lo, hi);
        let near = penalty_pattern_search(eval, scalar, &rough, lo, hi, sweep, 10000.0);
        if let Some(r) = repair_feasible(eval, &near, lo, hi, 100) {
            let _ = feasible_pattern_search(eval, scalar, &r.x, lo, hi, 2 * sweep);
        }
    }
}

/// The extreme of each polished objective on `front` (ties broken by the remaining objectives).
fn report_endpoints(front: &[Evaluated], diag: &mut PolishDiagnostics) {
    for pos in 0..diag.anchor_values.len() {
        let k = diag.anchor_objectives[pos];
        if let Some(best) = front.iter().min_by(|a, b| {
            a.f[k]
                .partial_cmp(&b.f[k])
                .unwrap_or(std::cmp::Ordering::Equal)
                .then_with(|| a.f.partial_cmp(&b.f).unwrap_or(std::cmp::Ordering::Equal))
        }) {
            diag.anchor_values[pos] = best.f[k];
            diag.anchor_designs[pos] = best.x.clone();
        }
    }
}

/// Relative slack the other objectives may take while one is polished, and the gain that makes a point count as
/// dominated within that slack.
pub const DOMINANCE_SLACK: f64 = 1e-4;
pub const DOMINANCE_GAIN: f64 = 5e-4;
const POLISH_EVALS: usize = 60;
const POLISH_ITERATIONS: usize = 40;
const POLISH_ROUNDS: usize = 4;
const SINGLE_ROUNDS: usize = 100;
const EXTREME_BAND: f64 = 1e-6;

/// `b` is no worse than `a` in every objective up to `DOMINANCE_SLACK` and better in one by more than `DOMINANCE_GAIN`
/// (both relative). An objective's own minimum can satisfy this against its neighbour, so `tight_front` exempts it.
pub fn tolerance_dominates(b: &[f64], a: &[f64]) -> bool {
    let scale = |k: usize| a[k].abs().max(b[k].abs()).max(1e-12);
    (0..a.len()).all(|k| b[k] - a[k] <= DOMINANCE_SLACK * scale(k))
        && (0..a.len()).any(|k| a[k] - b[k] > DOMINANCE_GAIN * scale(k))
}

/// Projected gradient descent on objective `k` along the level sets of the others (finite differences in unit box
/// coordinates): the step is tangent to the held objectives, then corrected back onto them. Coordinate searches stall on
/// such curved sets. Only strictly feasible iterates with no held objective above its cap are accepted.
fn descend_holding<F: FnMut(&[f64]) -> (Vec<f64>, f64)>(
    eval: &mut F,
    k: usize,
    caps: &[f64],
    x0: &[f64],
    lo: &[f64],
    hi: &[f64],
) -> Vec<f64> {
    let d = x0.len();
    let width: Vec<f64> = (0..d).map(|i| (hi[i] - lo[i]).max(1e-300)).collect();
    let from_unit = |u: &[f64]| -> Vec<f64> { (0..d).map(|i| lo[i] + u[i] * width[i]).collect() };
    let dot = |a: &[f64], b: &[f64]| -> f64 { a.iter().zip(b).map(|(x, y)| x * y).sum() };
    let mut u: Vec<f64> = (0..d).map(|i| ((x0[i] - lo[i]) / width[i]).clamp(0.0, 1.0)).collect();
    let (mut f, cv) = eval(x0);
    if cv != 0.0 || f.iter().any(|v| !v.is_finite()) {
        return x0.to_vec();
    }
    let mut step = 0.1f64;
    for _ in 0..POLISH_ITERATIONS {
        let mut grad = vec![vec![0.0; d]; f.len()];
        for i in 0..d {
            let h = if u[i] + 1e-6 <= 1.0 { 1e-6 } else { -1e-6 };
            let mut v = u.clone();
            v[i] += h;
            let (g, _) = eval(&from_unit(&v));
            for j in 0..f.len() {
                grad[j][i] = if g[j].is_finite() { (g[j] - f[j]) / h } else { 0.0 };
            }
        }
        // coordinates pinned at a bound the descent would push through are removed, then the direction is re-projected
        let mut pinned = vec![false; d];
        let mut dir = vec![0.0; d];
        for _ in 0..=d {
            dir = (0..d).map(|i| if pinned[i] { 0.0 } else { -grad[k][i] }).collect();
            let mut basis: Vec<Vec<f64>> = Vec::new();
            for j in (0..f.len()).filter(|j| *j != k) {
                let mut q: Vec<f64> = (0..d).map(|i| if pinned[i] { 0.0 } else { grad[j][i] }).collect();
                let size = dot(&q, &q).sqrt();
                for b in &basis {
                    let c = dot(&q, b);
                    q.iter_mut().zip(b).for_each(|(x, y)| *x -= c * y);
                }
                let norm = dot(&q, &q).sqrt();
                if norm > 1e-6 * size && norm > 0.0 {
                    q.iter_mut().for_each(|x| *x /= norm);
                    let c = dot(&dir, &q);
                    dir.iter_mut().zip(&q).for_each(|(x, y)| *x -= c * y);
                    basis.push(q);
                }
            }
            let mut grew = false;
            for i in 0..d {
                if !pinned[i] && ((u[i] <= 0.0 && dir[i] < 0.0) || (u[i] >= 1.0 && dir[i] > 0.0)) {
                    pinned[i] = true;
                    grew = true;
                }
            }
            if !grew {
                break;
            }
        }
        // One objective, constraints known only through their total violation: each normal met by a trial step is
        // projected out, so the step runs along the active constraints (two of them make plain correction zigzag).
        if f.len() == 1 {
            let mut normals: Vec<Vec<f64>> = Vec::new();
            for _ in 0..d {
                let size = dot(&dir, &dir).sqrt();
                if !(size > 0.0) {
                    break;
                }
                let probe: Vec<f64> = (0..d).map(|i| (u[i] + step.min(1e-3) * dir[i] / size).clamp(0.0, 1.0)).collect();
                let cv = eval(&from_unit(&probe)).1;
                if !(cv > 0.0) {
                    break;
                }
                let mut q: Vec<f64> = (0..d)
                    .map(|i| {
                        if pinned[i] {
                            return 0.0;
                        }
                        let h = if probe[i] + 1e-7 <= 1.0 { 1e-7 } else { -1e-7 };
                        let mut w = probe.clone();
                        w[i] += h;
                        (eval(&from_unit(&w)).1 - cv) / h
                    })
                    .collect();
                let before = dot(&q, &q).sqrt();
                for b in &normals {
                    let c = dot(&q, b);
                    q.iter_mut().zip(b).for_each(|(x, y)| *x -= c * y);
                }
                let after = dot(&q, &q).sqrt();
                if !(after > 1e-6 * before && after > 0.0) {
                    break;
                }
                q.iter_mut().for_each(|x| *x /= after);
                let c = dot(&dir, &q);
                dir.iter_mut().zip(&q).for_each(|(x, y)| *x -= c * y);
                normals.push(q);
            }
        }
        let norm = dot(&dir, &dir).sqrt();
        if !(norm > 1e-12) {
            break;
        }
        let mut accepted = false;
        while step > 1e-6 && !accepted {
            let mut v: Vec<f64> = (0..d).map(|i| (u[i] + step * dir[i] / norm).clamp(0.0, 1.0)).collect();
            for _ in 0..8 {
                let (g, cv) = eval(&from_unit(&v));
                if g.iter().any(|x| !x.is_finite()) {
                    break;
                }
                let over: Vec<usize> = (0..f.len()).filter(|j| *j != k && g[*j] > caps[*j]).collect();
                if over.is_empty() && cv == 0.0 {
                    if g[k] < f[k] {
                        u = v.clone();
                        f = g;
                        accepted = true;
                    }
                    break;
                }
                if cv > 0.0 {
                    // the step left the feasible set: a Newton step on the total violation brings it back
                    let slope: Vec<f64> = (0..d)
                        .map(|i| {
                            let h = if v[i] + 1e-7 <= 1.0 { 1e-7 } else { -1e-7 };
                            let mut w = v.clone();
                            w[i] += h;
                            (eval(&from_unit(&w)).1 - cv) / h
                        })
                        .collect();
                    let size = dot(&slope, &slope);
                    if !(size > 0.0) {
                        break;
                    }
                    for i in 0..d {
                        v[i] = (v[i] - (cv * (1.0 + 1e-6) / size) * slope[i]).clamp(0.0, 1.0);
                    }
                    continue;
                }
                for j in over {
                    let size = dot(&grad[j], &grad[j]);
                    if size > 0.0 {
                        // aim just inside the cap so one correction lands
                        let back = (g[j] - caps[j]) * 1.5 / size;
                        for i in 0..d {
                            v[i] = (v[i] - back * grad[j][i]).clamp(0.0, 1.0);
                        }
                    }
                }
            }
            step *= if accepted { 2.0 } else { 0.5 };
        }
        if !accepted {
            break;
        }
    }
    from_unit(&u)
}

/// The front point standing for objective `k`'s own minimum: among those within rounding of it, the one that is best in
/// the other objectives taken in order.
fn extreme_of(front: &[Evaluated], k: usize) -> Option<&Evaluated> {
    let best = front.iter().map(|e| e.f[k]).fold(f64::INFINITY, f64::min);
    let band = best + EXTREME_BAND * best.abs().max(1e-12);
    front.iter().filter(|e| e.f[k] <= band).min_by(|a, b| {
        let rest = |e: &Evaluated| (0..e.f.len()).filter(|j| *j != k).map(|j| e.f[j]).collect::<Vec<_>>();
        rest(a).partial_cmp(&rest(b)).unwrap_or(std::cmp::Ordering::Equal)
    })
}

/// The non-dominated front with points that are dominated within the slack removed. Each objective's extreme is kept:
/// the slack relation is not transitive, so where one objective is flat near its optimum every end point is "dominated"
/// by its slightly worse, much better-elsewhere neighbour, and removing them all would cut the front short.
fn tight_front(points: &[Evaluated]) -> Vec<Evaluated> {
    let all = pareto_front(points);
    let m = all.first().map_or(0, |e| e.f.len());
    let extremes: Vec<Vec<f64>> = (0..m).filter_map(|k| extreme_of(&all, k).map(|e| e.f.clone())).collect();
    all.iter()
        .filter(|a| extremes.contains(&a.f) || !all.iter().any(|b| tolerance_dominates(&b.f, &a.f)))
        .cloned()
        .collect()
}

/// Epsilon-constraint polish of a sampled front: from each point, lower one objective while no other rises above it.
/// Anchors get their lexicographic second pass the same way (their own objective is one of the held ones). Returns the
/// design reached from each point.
fn polish_front<F: FnMut(&[f64]) -> (Vec<f64>, f64)>(
    eval: &mut F,
    front: &[Evaluated],
    lo: &[f64],
    hi: &[f64],
) -> Vec<Vec<f64>> {
    let Some(m) = front.first().map(|e| e.f.len()) else {
        return Vec::new();
    };
    let mut reached = Vec::with_capacity(front.len());
    for point in front {
        let (mut x, mut held) = (point.x.clone(), point.f.clone());
        for k in 0..m {
            let caps: Vec<f64> = held.iter().map(|v| v + 0.5 * DOMINANCE_SLACK * v.abs().max(1e-12)).collect();
            x = descend_holding(eval, k, &caps, &x, lo, hi);
            let mut bounded = |x: &[f64]| {
                let (f, mut cv) = eval(x);
                for j in (0..f.len()).filter(|j| *j != k) {
                    if f[j] > caps[j] {
                        cv += (f[j] - caps[j]) / caps[j].abs().max(1e-12);
                    }
                }
                (f, cv)
            };
            let scale = held[k].abs().max(1e-12);
            let scalar = |f: &[f64]| f[k] / scale;
            if let Some((better, _)) = feasible_pattern_search(&mut bounded, &scalar, &x, lo, hi, POLISH_EVALS) {
                x = better.x;
                held = better.f;
            }
        }
        reached.push(x);
    }
    reached
}

/// Multi-objective optimiser used by the simulator: boundary-seeded NSGA-II, an archive of every feasible point it
/// evaluates, deterministic extreme-anchor polishing, and an evenly spaced Tchebycheff continuation sweep. Polishing
/// uses continuous penalties to cross infeasible space, then a strictly feasible multi-directional pattern search, so
/// active hard-constraint ridges and extreme corners are represented by exact feasible points.
pub fn nsga2_polished_with_report<F: FnMut(&[f64]) -> (Vec<f64>, f64)>(
    eval: &mut F,
    lo: &[f64],
    hi: &[f64],
    pop_size: usize,
    generations: usize,
    seed: u64,
) -> PolishedOptimization {
    let archive: std::cell::RefCell<Vec<Evaluated>> = std::cell::RefCell::new(Vec::new());
    let rec_evals = std::cell::Cell::new(0usize);
    // off while the front is polished: only the polished points are archived, not the thousands of steps towards them
    let archiving = std::cell::Cell::new(true);
    let mut rec = |x: &[f64]| {
        rec_evals.set(rec_evals.get() + 1);
        let (f, cv) = eval(x);
        if archiving.get() && cv == 0.0 && f.iter().all(|v| v.is_finite()) {
            let new = Evaluated {
                x: x.to_vec(),
                f: f.clone(),
                cv,
                rank: 0,
                crowd: 0.0,
            };
            let mut a = archive.borrow_mut();
            let duplicate = a.iter().any(|e| e.f == new.f);
            if !duplicate && !a.iter().any(|e| dominates(e, &new)) {
                a.retain(|e| !dominates(&new, e));
                a.push(new);
            }
        }
        (f, cv)
    };
    let seeds = boundary_seeds(lo, hi);
    let mut pop = nsga2_seeded(&mut rec, lo, hi, pop_size, generations, seed, &seeds);
    let after_nsga = rec_evals.get();
    let m = pop.first().map(|e| e.f.len()).unwrap_or(0);
    let mut diag = PolishDiagnostics::default();
    diag.nsga_evaluations = after_nsga;
    // one objective needs the anchor polish as much as several do: without it the answer is whatever sampling hit
    if m >= 1 && generations > 0 {
        let initial_front = pareto_front(&archive.borrow());
        if !initial_front.is_empty() {
            let initial_best: Vec<f64> = (0..m)
                .map(|k| {
                    initial_front
                        .iter()
                        .map(|e| e.f[k])
                        .fold(f64::INFINITY, f64::min)
                })
                .collect();
            let ideal: Vec<f64> = initial_best.clone();
            let nadir: Vec<f64> = (0..m)
                .map(|k| {
                    initial_front
                        .iter()
                        .map(|e| e.f[k])
                        .fold(f64::NEG_INFINITY, f64::max)
                })
                .collect();
            let span: Vec<f64> = (0..m)
                .map(|k| {
                    (nadir[k] - ideal[k])
                        .abs()
                        .max((ideal[k].abs() + nadir[k].abs()) * 1e-6)
                        .max(1e-12)
                })
                .collect();

            // Stage 1: one constrained anchor polish per objective. The starts combine the best feasible NSGA archive
            // points with deterministic box-face probes, avoiding dependence on one lucky population member.
            let stage1_start = rec_evals.get();
            let mut anchor_ok = true;
            let mut verification_evals = 0usize;
            // every anchor reached a fixed point within its own three restarts
            let mut anchors_clean = true;
            for k in 0..m {
                let scalar = |f: &[f64]| (f[k] - ideal[k]) / span[k];
                let mut starts: Vec<Evaluated> = pareto_front(&archive.borrow())
                    .into_iter()
                    .filter(|e| e.cv == 0.0)
                    .collect();
                starts.sort_by(|a, b| {
                    scalar(&a.f)
                        .partial_cmp(&scalar(&b.f))
                        .unwrap_or(std::cmp::Ordering::Equal)
                });
                starts.truncate(2);
                for probe in seeds.iter() {
                    if let Some((f, cv)) = Some(rec(probe)).filter(|(_, cv)| *cv == 0.0) {
                        starts.push(Evaluated {
                            x: probe.clone(),
                            f,
                            cv,
                            rank: 0,
                            crowd: 0.0,
                        });
                    }
                }
                let mut best_anchor: Option<Evaluated> = None;
                for s in starts {
                    let xp0 = penalty_polish(&mut rec, &scalar, &s.x, lo, hi);
                    let xp = penalty_pattern_search(&mut rec, &scalar, &xp0, lo, hi, 120, 10000.0);
                    let repaired = repair_feasible(&mut rec, &xp, lo, hi, 100);
                    let seed = repaired.unwrap_or_else(|| {
                        nearest_feasible(&archive.borrow(), &xp, lo, hi).unwrap_or(s.clone())
                    });
                    if let Some((e, _)) =
                        feasible_pattern_search(&mut rec, &scalar, &seed.x, lo, hi, 140)
                    {
                        let better = best_anchor
                            .as_ref()
                            .map(|b| scalar(&e.f) < scalar(&b.f))
                            .unwrap_or(true);
                        if better {
                            best_anchor = Some(e);
                        }
                    }
                }
                if let Some(mut a) = best_anchor {
                    // Every feasible trial is archived, including intermediate repair/simplex iterates that are not
                    // selected as a polished start endpoint. The certified extreme must be the best archived feasible
                    // point, not merely the final iterate of one local search path.
                    if let Some(best_seen) = archive
                        .borrow()
                        .iter()
                        .filter(|e| e.cv == 0.0)
                        .min_by(|x, y| {
                            x.f[k]
                                .partial_cmp(&y.f[k])
                                .unwrap_or(std::cmp::Ordering::Equal)
                        })
                        .cloned()
                    {
                        if best_seen.f[k] < a.f[k] {
                            a = best_seen;
                        }
                    }
                    // Independent endpoint verification: restart the strictly feasible perturbation search from the
                    // completed anchor after the multi-start polish. If that fresh perturbation finds a relative
                    // endpoint improvement above 1e-3, adopt it and verify again. The flag itself is decided below, on the
                    // reported endpoints.
                    let mut verified_anchor = false;
                    for _ in 0..3 {
                        let verify_start = rec_evals.get();
                        let check = endpoint_perturbation_check(&mut rec, &scalar, k, &a.x, lo, hi);
                        verification_evals += rec_evals.get() - verify_start;
                        let Some((hit, clean)) = check else {
                            break;
                        };
                        if clean {
                            verified_anchor = true;
                            break;
                        }
                        a = hit;
                        let polish_start = rec_evals.get();
                        if let Some((e, _)) =
                            feasible_pattern_search(&mut rec, &scalar, &a.x, lo, hi, 90)
                        {
                            if e.f[k] < a.f[k] {
                                a = e;
                            }
                        }
                        verification_evals += rec_evals.get() - polish_start;
                    }
                    anchors_clean &= verified_anchor;
                    diag.anchor_values.push(a.f[k]);
                    diag.anchor_designs.push(a.x.clone());
                    diag.anchor_objectives.push(k);
                } else {
                    anchor_ok = false;
                }
            }
            diag.anchors_polished = anchor_ok;
            diag.anchor_evaluations = rec_evals.get() - stage1_start;
            diag.endpoint_verification_evaluations = verification_evals;
            let stage2_start = rec_evals.get();

            // Stage 2: evenly spaced weighted-Tchebycheff continuation targets seeded from the nearest archive member.
            let front_after_anchors = pareto_front(&archive.borrow());
            let ideal2: Vec<f64> = (0..m)
                .map(|k| {
                    front_after_anchors
                        .iter()
                        .map(|e| e.f[k])
                        .fold(f64::INFINITY, f64::min)
                })
                .collect();
            let nadir2: Vec<f64> = (0..m)
                .map(|k| {
                    front_after_anchors
                        .iter()
                        .map(|e| e.f[k])
                        .fold(f64::NEG_INFINITY, f64::max)
                })
                .collect();
            let span2: Vec<f64> = (0..m)
                .map(|k| (nadir2[k] - ideal2[k]).abs().max(1e-12))
                .collect();
            let weights = tchebycheff_weights(m);
            let mut continuation_ok = true;
            for w in &weights {
                let scal = |f: &[f64]| -> f64 {
                    let mut worst = f64::NEG_INFINITY;
                    let mut sum = 0.0;
                    for k in 0..m {
                        let t = (f[k] - ideal2[k]) / span2[k];
                        worst = worst.max(w[k] * t);
                        sum += t;
                    }
                    worst + 1e-3 * sum
                };
                let start = pareto_front(&archive.borrow())
                    .iter()
                    .min_by(|a, b| {
                        scal(&a.f)
                            .partial_cmp(&scal(&b.f))
                            .unwrap_or(std::cmp::Ordering::Equal)
                    })
                    .cloned();
                if let Some(s0) = start {
                    let xp0 = penalty_polish(&mut rec, &scal, &s0.x, lo, hi);
                    let xp = penalty_pattern_search(&mut rec, &scal, &xp0, lo, hi, 90, 10000.0);
                    let repaired = repair_feasible(&mut rec, &xp, lo, hi, 100);
                    let seed = repaired.unwrap_or_else(|| {
                        nearest_feasible(&archive.borrow(), &xp, lo, hi).unwrap_or(s0.clone())
                    });
                    if rec(&seed.x).1 != 0.0 {
                        continuation_ok = false;
                    }
                }
            }
            diag.continuation_evaluations = rec_evals.get() - stage2_start;
            let mut final_front = pareto_front(&archive.borrow());
            // Report the final non-dominated extreme, not an intermediate anchor iterate that continuation later
            // dominated (important when an extreme objective has a plateau: the Pareto endpoint is the constraint-active
            // tie point, not merely the first point reaching the plateau).
            report_endpoints(&final_front, &mut diag);
            // The claim is about the reported endpoints, so they are what gets verified. Each one is scanned with the same
            // fixed-radius test as the anchors; a real improvement is followed (strictly feasible search), the endpoints are
            // read again, and the scan repeats until every one is a fixed point. Each repeat means some endpoint improved
            // by more than the tolerance, and the repeat count is bounded: without a fixed point the flag stays false.
            let mut endpoint_verified = false;
            if anchor_ok && continuation_ok {
                let sweep = positive_spanning_directions(lo.len()).len();
                for round in 0..ENDPOINT_SETTLE_ROUNDS {
                    let mut settled = true;
                    for pos in 0..diag.anchor_values.len() {
                        let k = diag.anchor_objectives[pos];
                        let scalar = |f: &[f64]| (f[k] - ideal[k]) / span[k];
                        let verify_start = rec_evals.get();
                        match endpoint_perturbation_check(&mut rec, &scalar, k, &diag.anchor_designs[pos], lo, hi) {
                            Some((_, true)) => {}
                            Some((hit, false)) => {
                                settled = false;
                                let budget = ENDPOINT_SETTLE_SWEEPS * sweep;
                                let _ = feasible_pattern_search(&mut rec, &scalar, &hit.x, lo, hi, budget);
                            }
                            None => settled = false,
                        }
                        verification_evals += rec_evals.get() - verify_start;
                    }
                    // A front whose anchors and first scan were clean is verified as before. One that needed more work has
                    // had more chances to pass a scan that can not see past a narrow feasible cone, so it must also
                    // survive restarts that cross infeasible space.
                    if settled && !(anchors_clean && round == 0) {
                        for pos in 0..diag.anchor_values.len() {
                            let k = diag.anchor_objectives[pos];
                            let scalar = |f: &[f64]| (f[k] - ideal[k]) / span[k];
                            let verify_start = rec_evals.get();
                            challenge_endpoint(&mut rec, &scalar, &archive, &seeds, lo, hi);
                            verification_evals += rec_evals.get() - verify_start;
                            let held = diag.anchor_values[pos];
                            let best = archive.borrow().iter().map(|e| e.f[k]).fold(f64::INFINITY, f64::min);
                            if (held - best) / held.abs().max(best.abs()).max(1e-12) > ENDPOINT_TOL {
                                settled = false;
                            }
                        }
                    }
                    if settled {
                        endpoint_verified = true;
                        break;
                    }
                    final_front = pareto_front(&archive.borrow());
                    report_endpoints(&final_front, &mut diag);
                }
                diag.endpoint_verification_evaluations = verification_evals;
            }
            diag.endpoint_verified = endpoint_verified;
            diag.polish_improved_endpoints = (0..m).any(|k| {
                let best = final_front
                    .iter()
                    .map(|e| e.f[k])
                    .fold(f64::INFINITY, f64::min);
                best < initial_best[k] - 1e-9 * (1.0 + initial_best[k].abs())
            });
        }
    }
    // objective vectors the polish reached
    let mut seen: Vec<Vec<f64>> = Vec::new();
    if m >= 2 && generations > 0 {
        // polishing moves points, so the sample of the front it leaves may hold some it has not seen: repeat for those
        let mut tried: Vec<Vec<f64>> = Vec::new();
        for _ in 0..POLISH_ROUNDS {
            let mut todo = thin_front(tight_front(&archive.borrow()), FRONT_CAP);
            todo.retain(|e| !tried.contains(&e.f) && !seen.contains(&e.f));
            if todo.is_empty() {
                break;
            }
            archiving.set(false);
            let polished = polish_front(&mut rec, &todo, lo, hi);
            archiving.set(true);
            for x in &polished {
                seen.push(rec(x).0);
            }
            tried.extend(todo.into_iter().map(|e| e.f));
        }
        // An objective's extreme stays on the front whatever its neighbours offer, so it is tightened in its own right:
        // hold that objective where it is, within rounding, and lower the others in order.
        archiving.set(false);
        let ends: Vec<Option<Evaluated>> = {
            let all = pareto_front(&archive.borrow());
            (0..m).map(|k| extreme_of(&all, k).cloned()).collect()
        };
        for (k, end) in ends.into_iter().enumerate() {
            let Some(end) = end else { continue };
            let mut caps = vec![f64::INFINITY; m];
            caps[k] = end.f[k] + 0.5 * EXTREME_BAND * end.f[k].abs().max(1e-12);
            let mut x = end.x;
            for j in (0..m).filter(|j| *j != k) {
                x = descend_holding(&mut rec, j, &caps, &x, lo, hi);
                let mut bounded = |x: &[f64]| {
                    let (f, mut cv) = rec(x);
                    for i in (0..m).filter(|i| *i != j) {
                        if f[i] > caps[i] {
                            cv += (f[i] - caps[i]) / caps[i].abs().max(1e-12);
                        }
                    }
                    (f, cv)
                };
                let scale = end.f[j].abs().max(1e-12);
                let scalar = |f: &[f64]| f[j] / scale;
                if let Some((better, _)) = feasible_pattern_search(&mut bounded, &scalar, &x, lo, hi, POLISH_EVALS) {
                    x = better.x;
                }
                caps[j] = rec(&x).0[j];
            }
            archiving.set(true);
            seen.push(rec(&x).0);
            archiving.set(false);
        }
        archiving.set(true);
    }
    // a single optimum can lie far along curved constraints: walk down them until a pass stops gaining
    if m == 1 && generations > 0 {
        let start = pareto_front(&archive.borrow()).first().cloned();
        if let Some(best) = start {
            let (mut x, mut value) = (best.x, best.f[0]);
            archiving.set(false);
            for _ in 0..SINGLE_ROUNDS {
                let next = descend_holding(&mut rec, 0, &[f64::INFINITY], &x, lo, hi);
                let (f, cv) = rec(&next);
                if cv != 0.0 || !(f[0] < value - 1e-7 * value.abs().max(1e-12)) {
                    break;
                }
                x = next;
                value = f[0];
            }
            archiving.set(true);
            rec(&x);
        }
    }
    let mut front = pareto_front(&archive.into_inner());
    if m >= 2 {
        front = tight_front(&front);
        // report polished points only (an objective's best is always kept): an unpolished neighbour that no sample
        // happens to dominate can still sit well off the true front
        let best: Vec<f64> = (0..m)
            .map(|k| front.iter().map(|e| e.f[k]).fold(f64::INFINITY, f64::min))
            .collect();
        if front.iter().filter(|e| seen.contains(&e.f)).count() > FRONT_CAP / 4 {
            front.retain(|e| seen.contains(&e.f) || (0..m).any(|k| e.f[k] <= best[k]));
        }
        // the feasible population is superseded by the polished front; keeping it would bring dominated points back
        pop.retain(|a| a.cv != 0.0);
    }
    if !diag.anchor_values.is_empty() {
        report_endpoints(&front, &mut diag);      // the anchors are whatever the final front holds
    }
    diag.polished_points = front.len();
    pop.extend(thin_front(front, FRONT_CAP));
    PolishedOptimization {
        population: pop,
        polish: diag,
    }
}

/// Compatibility wrapper for callers that only need the population.
pub fn nsga2_polished<F: FnMut(&[f64]) -> (Vec<f64>, f64)>(
    eval: &mut F,
    lo: &[f64],
    hi: &[f64],
    pop_size: usize,
    generations: usize,
    seed: u64,
) -> Vec<Evaluated> {
    nsga2_polished_with_report(eval, lo, hi, pop_size, generations, seed).population
}

/// Maximum number of archive points returned alongside the final population.
pub const FRONT_CAP: usize = 96;

/// Deterministic farthest-point thinning in normalised objective space: keeps each objective's extreme and spreads the
/// rest evenly, so a dense archive front collapses to `cap` points with a negligible hypervolume loss.
pub fn thin_front(front: Vec<Evaluated>, cap: usize) -> Vec<Evaluated> {
    if front.len() <= cap || front.is_empty() {
        return front;
    }
    let m = front[0].f.len();
    let lo: Vec<f64> = (0..m)
        .map(|k| front.iter().map(|e| e.f[k]).fold(f64::INFINITY, f64::min))
        .collect();
    let hi: Vec<f64> = (0..m)
        .map(|k| {
            front
                .iter()
                .map(|e| e.f[k])
                .fold(f64::NEG_INFINITY, f64::max)
        })
        .collect();
    let norm = |e: &Evaluated, k: usize| (e.f[k] - lo[k]) / (hi[k] - lo[k]).abs().max(1e-300);
    let dist = |a: usize, b: usize| -> f64 {
        (0..m)
            .map(|k| (norm(&front[a], k) - norm(&front[b], k)).powi(2))
            .sum::<f64>()
    };
    let mut chosen: Vec<usize> = Vec::with_capacity(cap);
    for k in 0..m {
        let i = (0..front.len())
            .min_by(|&a, &b| {
                front[a].f[k]
                    .partial_cmp(&front[b].f[k])
                    .unwrap_or(std::cmp::Ordering::Equal)
            })
            .unwrap_or(0);
        if !chosen.contains(&i) {
            chosen.push(i);
        }
    }
    let mut nearest: Vec<f64> = (0..front.len())
        .map(|i| {
            chosen
                .iter()
                .map(|&c| dist(i, c))
                .fold(f64::INFINITY, f64::min)
        })
        .collect();
    while chosen.len() < cap {
        let (mut best, mut bd) = (0usize, -1.0f64);
        for (i, d) in nearest.iter().enumerate() {
            if *d > bd {
                bd = *d;
                best = i;
            }
        }
        if bd <= 0.0 {
            break;
        }
        chosen.push(best);
        for i in 0..front.len() {
            nearest[i] = nearest[i].min(dist(i, best));
        }
    }
    chosen.sort_unstable();
    chosen.into_iter().map(|i| front[i].clone()).collect()
}

/// Evenly spread positive weight vectors on the simplex (the extreme-objective corners included).
fn tchebycheff_weights(m: usize) -> Vec<Vec<f64>> {
    let mut out: Vec<Vec<f64>> = Vec::new();
    if m == 2 {
        // 22 evenly spaced continuation targets, endpoints included but never exactly zero-weighted.
        for i in 0..=21 {
            let a = i as f64 / 21.0;
            out.push(vec![(a).max(0.02), (1.0 - a).max(0.02)]);
        }
    } else if m == 3 {
        // 21 positive simplex-lattice targets (sum steps = 5).
        let steps = 5usize;
        for i in 0..=steps {
            for j in 0..=(steps - i) {
                let mut w = vec![0.02f64; m];
                w[0] = (i as f64 / steps as f64).max(0.02);
                w[1] = (j as f64 / steps as f64).max(0.02);
                w[2] = ((steps - i - j) as f64 / steps as f64).max(0.02);
                out.push(w);
            }
        }
    } else {
        // Polishing remains well-defined in higher dimensions: objective corners plus deterministic cyclic
        // pair blends, capped at 24 targets.
        for k in 0..m {
            let mut w = vec![0.02f64; m];
            w[k] = 1.0;
            out.push(w);
        }
        let mut shift = 0usize;
        while out.len() < 24 {
            let a = shift % m;
            let b = (shift + 1) % m;
            for t in [0.25, 0.5, 0.75] {
                let mut w = vec![0.02f64; m];
                w[a] = t;
                w[b] = 1.0 - t;
                out.push(w);
                if out.len() >= 24 {
                    break;
                }
            }
            shift += 1;
        }
    }
    out
}

/// Non-dominated feasible subset, sorted lexicographically by objective vector.
pub fn pareto_front(pop: &[Evaluated]) -> Vec<Evaluated> {
    let feas: Vec<&Evaluated> = pop.iter().filter(|e| e.cv == 0.0).collect();
    let mut out: Vec<Evaluated> = feas
        .iter()
        .filter(|a| !feas.iter().any(|b| dominates(b, a)))
        .map(|e| (*e).clone())
        .collect();
    out.sort_by(|a, b| a.f.partial_cmp(&b.f).unwrap_or(std::cmp::Ordering::Equal));
    out.dedup_by(|a, b| a.f == b.f);
    out
}

/// Exact dominated hypervolume (minimisation) for 1, 2 or 3 objectives; None for more.
pub fn hypervolume(points: &[Vec<f64>], reference: &[f64]) -> Option<f64> {
    let m = reference.len();
    let pts: Vec<Vec<f64>> = points
        .iter()
        .filter(|p| p.len() == m && p.iter().zip(reference).all(|(x, r)| x.is_finite() && x < r))
        .cloned()
        .collect();
    Some(hv_recursive(&pts, reference, m))
}

/// Exact dimension-sweep hypervolume recursion. The 2-D base case is linearithmic; higher dimensions slice the
/// reference box along the final objective and integrate the lower-dimensional dominated union exactly.
fn hv_recursive(points: &[Vec<f64>], reference: &[f64], dim: usize) -> f64 {
    if points.is_empty() || dim == 0 {
        return 0.0;
    }
    if dim == 1 {
        return points
            .iter()
            .map(|p| reference[0] - p[0])
            .fold(0.0, f64::max);
    }
    if dim == 2 {
        return hv2(points, reference);
    }
    let z = dim - 1;
    let mut sorted = points.to_vec();
    sorted.sort_by(|a, b| a[z].partial_cmp(&b[z]).unwrap_or(std::cmp::Ordering::Equal));
    let mut vol = 0.0;
    for i in 0..sorted.len() {
        let z_next = if i + 1 < sorted.len() {
            sorted[i + 1][z]
        } else {
            reference[z]
        };
        let dz = z_next - sorted[i][z];
        if dz > 0.0 {
            let slice: Vec<Vec<f64>> = sorted[..=i].iter().map(|p| p[..z].to_vec()).collect();
            vol += hv_recursive(&slice, &reference[..z], z) * dz;
        }
    }
    vol
}

/// Direction-aware effective hypervolume reference in the internal minimisation frame.
///
/// A requested coordinate is honoured only when finite and strictly worse than every feasible front coordinate
/// (`x < r` for minimisation). Unset, non-finite, or non-dominating coordinates are replaced deterministically by a
/// conservative nadir-plus-padding anchor, so positive minimisation objectives are never filtered out by a legacy zero.
pub fn effective_reference(points: &[Vec<f64>], requested: &[f64]) -> (Vec<f64>, bool) {
    let m = requested.len();
    if m == 0 || points.is_empty() {
        return (requested.to_vec(), false);
    }
    let mut out = vec![f64::NAN; m];
    for k in 0..m {
        let vals: Vec<f64> = points
            .iter()
            .filter_map(|p| p.get(k))
            .copied()
            .filter(|v| v.is_finite())
            .collect();
        if vals.is_empty() {
            return (requested.to_vec(), false);
        }
        let ideal = vals.iter().copied().fold(f64::INFINITY, f64::min);
        let nadir = vals.iter().copied().fold(f64::NEG_INFINITY, f64::max);
        let req = requested[k];
        if req.is_finite() && vals.iter().all(|v| *v < req) {
            out[k] = req;
        } else {
            let span = (nadir - ideal).abs();
            out[k] = nadir + (0.1 * span).max(0.05 * nadir.abs()).max(1e-6);
        }
    }
    let valid = out.iter().all(|r| r.is_finite())
        && points
            .iter()
            .all(|p| p.len() == m && p.iter().zip(&out).all(|(x, r)| x.is_finite() && x < r));
    (out, valid)
}

fn hv2(points: &[Vec<f64>], r: &[f64]) -> f64 {
    let mut pts: Vec<(f64, f64)> = points.iter().map(|p| (p[0], p[1])).collect();
    pts.sort_by(|a, b| {
        a.0.partial_cmp(&b.0)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then(a.1.partial_cmp(&b.1).unwrap_or(std::cmp::Ordering::Equal))
    });
    let mut area = 0.0;
    let mut best_y = r[1];
    for (x, y) in pts {
        if y < best_y {
            area += (r[0] - x) * (best_y - y);
            best_y = y;
        }
    }
    area
}

/// Nelder-Mead simplex minimisation inside a box (points are clamped; deterministic initial simplex).
pub fn nelder_mead<F: FnMut(&[f64]) -> f64>(
    f: &mut F,
    x0: &[f64],
    lo: &[f64],
    hi: &[f64],
    max_evals: usize,
) -> (Vec<f64>, f64) {
    let d = x0.len();
    let clampv = |x: &mut Vec<f64>| {
        for j in 0..d {
            x[j] = x[j].clamp(lo[j], hi[j]);
        }
    };
    let mut simplex: Vec<(Vec<f64>, f64)> = Vec::with_capacity(d + 1);
    let mut evals = 0usize;
    let mut fx = |x: &[f64], evals: &mut usize| {
        *evals += 1;
        let v = f(x);
        if v.is_nan() {
            f64::INFINITY
        } else {
            v
        }
    };
    simplex.push((x0.to_vec(), fx(x0, &mut evals)));
    for j in 0..d {
        let mut x = x0.to_vec();
        let step = 0.05 * (hi[j] - lo[j]);
        x[j] = if x[j] + step <= hi[j] {
            x[j] + step
        } else {
            x[j] - step
        };
        let v = fx(&x, &mut evals);
        simplex.push((x, v));
    }
    while evals < max_evals {
        simplex.sort_by(|a, b| a.1.partial_cmp(&b.1).unwrap_or(std::cmp::Ordering::Equal));
        if (simplex[d].1 - simplex[0].1).abs() <= 1e-14 * (1.0 + simplex[0].1.abs()) {
            break;
        }
        let mut c = vec![0.0; d];
        for (x, _) in simplex.iter().take(d) {
            for j in 0..d {
                c[j] += x[j] / d as f64;
            }
        }
        let worst = simplex[d].clone();
        let mut xr: Vec<f64> = (0..d).map(|j| c[j] + (c[j] - worst.0[j])).collect();
        clampv(&mut xr);
        let fr = fx(&xr, &mut evals);
        if fr < simplex[0].1 {
            let mut xe: Vec<f64> = (0..d).map(|j| c[j] + 2.0 * (c[j] - worst.0[j])).collect();
            clampv(&mut xe);
            let fe = fx(&xe, &mut evals);
            simplex[d] = if fe < fr { (xe, fe) } else { (xr, fr) };
        } else if fr < simplex[d - 1].1 {
            simplex[d] = (xr, fr);
        } else {
            let mut xc: Vec<f64> = (0..d).map(|j| c[j] + 0.5 * (worst.0[j] - c[j])).collect();
            clampv(&mut xc);
            let fc = fx(&xc, &mut evals);
            if fc < worst.1 {
                simplex[d] = (xc, fc);
            } else {
                let best = simplex[0].0.clone();
                for s in simplex.iter_mut().skip(1) {
                    let xs: Vec<f64> = (0..d).map(|j| best[j] + 0.5 * (s.0[j] - best[j])).collect();
                    let v = fx(&xs, &mut evals);
                    *s = (xs, v);
                }
            }
        }
    }
    simplex.sort_by(|a, b| a.1.partial_cmp(&b.1).unwrap_or(std::cmp::Ordering::Equal));
    simplex.swap_remove(0)
}

/// Projected L-BFGS (memory 6) with central-difference gradients and Armijo backtracking inside the box.
pub fn lbfgs_box<F: FnMut(&[f64]) -> f64>(
    f: &mut F,
    x0: &[f64],
    lo: &[f64],
    hi: &[f64],
    max_iters: usize,
) -> (Vec<f64>, f64) {
    let d = x0.len();
    let proj = |x: &mut Vec<f64>| {
        for j in 0..d {
            x[j] = x[j].clamp(lo[j], hi[j]);
        }
    };
    let grad = |f: &mut F, x: &[f64]| -> Vec<f64> {
        let mut g = vec![0.0; d];
        let mut xp = x.to_vec();
        for j in 0..d {
            let h = 1e-6 * (hi[j] - lo[j]).max(1e-12);
            xp[j] = (x[j] + h).min(hi[j]);
            let up = xp[j];
            let fp = f(&xp);
            xp[j] = (x[j] - h).max(lo[j]);
            let dn = xp[j];
            let fm = f(&xp);
            xp[j] = x[j];
            g[j] = if up > dn { (fp - fm) / (up - dn) } else { 0.0 };
        }
        g
    };
    let mut x = x0.to_vec();
    proj(&mut x);
    let mut fx = f(&x);
    if !fx.is_finite() {
        return (x, fx);
    }
    let mut g = grad(f, &x);
    let mut s_hist: Vec<Vec<f64>> = Vec::new();
    let mut y_hist: Vec<Vec<f64>> = Vec::new();
    for _ in 0..max_iters {
        // two-loop recursion
        let mut q = g.clone();
        let mut alphas = Vec::new();
        for (s, y) in s_hist.iter().zip(&y_hist).rev() {
            let rho = 1.0 / s.iter().zip(y).map(|(a, b)| a * b).sum::<f64>();
            let a = rho * s.iter().zip(&q).map(|(a, b)| a * b).sum::<f64>();
            for j in 0..d {
                q[j] -= a * y[j];
            }
            alphas.push((a, rho));
        }
        if let (Some(s), Some(y)) = (s_hist.last(), y_hist.last()) {
            let gamma = s.iter().zip(y).map(|(a, b)| a * b).sum::<f64>()
                / y.iter().map(|v| v * v).sum::<f64>();
            for v in q.iter_mut() {
                *v *= gamma;
            }
        } else {
            let scale = g.iter().map(|v| v.abs()).fold(0.0, f64::max).max(1e-300);
            let span = (0..d).map(|j| hi[j] - lo[j]).fold(0.0, f64::max);
            for v in q.iter_mut() {
                *v *= 0.01 * span / scale;
            }
        }
        for ((s, y), (a, rho)) in s_hist.iter().zip(&y_hist).zip(alphas.iter().rev()) {
            let b = rho * y.iter().zip(&q).map(|(a, b)| a * b).sum::<f64>();
            for j in 0..d {
                q[j] += s[j] * (a - b);
            }
        }
        let mut t = 1.0;
        let mut accepted = false;
        let mut xn = x.clone();
        let mut fnew = fx;
        for _ in 0..30 {
            xn = (0..d).map(|j| x[j] - t * q[j]).collect();
            proj(&mut xn);
            fnew = f(&xn);
            let decrease: f64 = (0..d).map(|j| g[j] * (x[j] - xn[j])).sum();
            if fnew.is_finite() && fnew <= fx - 1e-4 * decrease && fnew < fx {
                accepted = true;
                break;
            }
            t *= 0.5;
        }
        if !accepted {
            break;
        }
        let gn = grad(f, &xn);
        let s: Vec<f64> = (0..d).map(|j| xn[j] - x[j]).collect();
        let y: Vec<f64> = (0..d).map(|j| gn[j] - g[j]).collect();
        if s.iter().zip(&y).map(|(a, b)| a * b).sum::<f64>() > 1e-300 {
            s_hist.push(s);
            y_hist.push(y);
            if s_hist.len() > 6 {
                s_hist.remove(0);
                y_hist.remove(0);
            }
        }
        let rel = (fx - fnew).abs() / (1.0 + fx.abs());
        x = xn;
        fx = fnew;
        g = gn;
        if rel < 1e-13 {
            break;
        }
    }
    (x, fx)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn splitmix_reference_sequence() {
        let mut r = SplitMix64(1234567);
        assert_eq!(r.next_u64(), 6457827717110365317);
        assert_eq!(r.next_u64(), 3203168211198807973);
    }

    #[test]
    fn lhs_stratifies_every_dimension() {
        let mut r = SplitMix64(7);
        let pts = latin_hypercube(&mut r, &[0.0, 10.0], &[1.0, 20.0], 16);
        for j in 0..2 {
            let mut bins: Vec<usize> = pts
                .iter()
                .map(|p| ((p[j] - [0.0, 10.0][j]) / [1.0, 10.0][j] * 16.0) as usize)
                .collect();
            bins.sort_unstable();
            assert_eq!(bins, (0..16).collect::<Vec<_>>());
        }
    }

    #[test]
    fn hypervolume_exact_2d_3d() {
        let hv = hypervolume(
            &[vec![1.0, 3.0], vec![2.0, 2.0], vec![3.0, 1.0]],
            &[4.0, 4.0],
        )
        .unwrap();
        assert!((hv - 6.0).abs() < 1e-12);
        let hv3 = hypervolume(&[vec![1.0, 1.0, 1.0]], &[2.0, 2.0, 2.0]).unwrap();
        assert!((hv3 - 1.0).abs() < 1e-12);
        let hv3b = hypervolume(
            &[vec![0.0, 1.0, 1.0], vec![1.0, 0.0, 1.0]],
            &[2.0, 2.0, 2.0],
        )
        .unwrap();
        assert!((hv3b - 3.0).abs() < 1e-12);
        assert!((hypervolume(&[vec![0.0; 4]], &[1.0; 4]).unwrap() - 1.0).abs() < 1e-12);
    }

    #[test]
    fn nsga2_recovers_schaffer_front_deterministically() {
        let mut f = |x: &[f64]| (vec![x[0] * x[0], (x[0] - 2.0) * (x[0] - 2.0)], 0.0);
        let a = nsga2(&mut f, &[-5.0], &[5.0], 24, 30, 42);
        let b = nsga2(&mut f, &[-5.0], &[5.0], 24, 30, 42);
        let fa = pareto_front(&a);
        assert_eq!(fa.len(), pareto_front(&b).len());
        assert!(fa.iter().all(|e| e.x[0] >= -1e-3 && e.x[0] <= 2.0 + 1e-3));
    }

    #[test]
    fn local_refiners_find_rosenbrock_minimum() {
        let mut rosen = |x: &[f64]| (1.0 - x[0]).powi(2) + 100.0 * (x[1] - x[0] * x[0]).powi(2);
        let (x, v) = nelder_mead(&mut rosen, &[-1.2, 1.0], &[-2.0, -2.0], &[2.0, 2.0], 4000);
        assert!(v < 1e-8 && (x[0] - 1.0).abs() < 1e-3);
        let (x2, v2) = lbfgs_box(&mut rosen, &[-1.2, 1.0], &[-2.0, -2.0], &[2.0, 2.0], 500);
        assert!(v2 < 1e-6 && (x2[1] - 1.0).abs() < 1e-2, "{v2} {x2:?}");
    }

    /// A smooth 3-variable, 2-objective, constrained problem of the complexity of a vehicle-hull sweep
    /// (minimise mass, maximise range, power budget): the production settings must reach >= 99 % of the
    /// brute-force hypervolume.
    fn hull_like(x: &[f64]) -> (Vec<f64>, f64) {
        let (v, d, l) = (x[0], x[1], x[2]);
        let mass = 8.0 + 3.2 * l * d * d + 1.4 * v * v + 0.9 * l;
        let power = 18.0 * v * v * v * (0.4 + 0.8 * d * d / l.sqrt()) + 12.0 * v;
        let range =
            4.0e5 * (0.6 * d * l.sqrt()) / (power / 100.0 + 0.3 * v) * (1.0 - 0.08 * mass / 40.0);
        (vec![mass, -range], (power - 90.0).max(0.0))
    }

    #[test]
    fn moo_hv_matches_brute_force_on_smooth_3var_problem() {
        let (lo, hi) = ([1.2, 0.15, 1.0], [4.5, 0.45, 3.0]);
        let reference = [60.0, 0.0];
        // brute force over a fine grid
        let n = 60usize;
        let mut cloud: Vec<Vec<f64>> = Vec::new();
        for i in 0..n {
            for j in 0..n {
                for k in 0..n {
                    let x = [
                        lo[0] + (hi[0] - lo[0]) * i as f64 / (n - 1) as f64,
                        lo[1] + (hi[1] - lo[1]) * j as f64 / (n - 1) as f64,
                        lo[2] + (hi[2] - lo[2]) * k as f64 / (n - 1) as f64,
                    ];
                    let (f, cv) = hull_like(&x);
                    if cv == 0.0 {
                        cloud.push(f);
                    }
                }
            }
        }
        let brute = hypervolume(&cloud, &reference).unwrap();
        // every seed, not one lucky one: the polish must make the result seed-robust
        for seed in [1u64, 2, 3, 20260101] {
            let mut f = hull_like;
            let pop = nsga2_polished(&mut f, &lo, &hi, 32, 25, seed);
            let front: Vec<Vec<f64>> = pareto_front(&pop).iter().map(|e| e.f.clone()).collect();
            let ratio = hypervolume(&front, &reference).unwrap() / brute;
            assert!(ratio >= 0.99, "seed {seed}: hv ratio {ratio}");
            assert!(ratio <= 1.01, "seed {seed}: cannot beat the brute-force grid by more than its resolution: {ratio}");
            assert!(
                front.len() <= 2 * FRONT_CAP,
                "seed {seed}: front stays bounded ({})",
                front.len()
            );
        }
    }

    fn tank_audit_like(x: &[f64]) -> (Vec<f64>, f64) {
        let (r, l, t) = (x[0], x[1], x[2]);
        let pi = std::f64::consts::PI;
        let area = 2.0 * pi * r * l + 2.0 * pi * r * r;
        let mp = 1140.0 * pi * r * r * l;
        let ms = 2780.0 * area * t;
        let stress = 2500000.0 * r / t;
        // Same thickness-dependent analytic regression fixture as the Python offline regression: it is universal
        // optimizer input here (no production branching), chosen so both audited exact endpoints are constraint-consistent.
        let q = 0.9 * area * libm::pow(t, -0.4) * libm::pow(0.02, -0.6);
        let aspect = l / (2.0 * r);
        let cv = ((stress - 120.0e6) / 120.0e6).max(0.0)
            + ((q - 500.0) / 500.0).max(0.0)
            + ((1200.0 - mp) / 1200.0).max(0.0)
            + (1.0 - aspect).max(0.0)
            + ((aspect - 3.0) / 3.0).max(0.0);
        (vec![-mp, ms], cv)
    }

    fn heater_audit_like(x: &[f64]) -> (Vec<f64>, f64) {
        let (t2, area) = (x[0], x[1]);
        let dt = t2 - 300.0;
        let dh = 1040.0 * dt + 0.09 * dt * dt;
        let q = dh / area;
        let cv = ((q - 900000.0) / 900000.0).max(0.0)
            + ((500000.0 - dh) / 500000.0).max(0.0);
        (vec![-t2, area], cv)
    }

    fn best_front_values(front: &[Evaluated], k: usize) -> (f64, f64) {
        let mn = front.iter().map(|e| e.f[k]).fold(f64::INFINITY, f64::min);
        let mx = front.iter().map(|e| e.f[k]).fold(f64::NEG_INFINITY, f64::max);
        (mn, mx)
    }

    #[test]
    fn p0_tank_polishing_reaches_both_audit_endpoints() {
        let mut f = tank_audit_like;
        let out = nsga2_polished_with_report(&mut f, &[0.3, 0.5, 0.005], &[0.8, 3.0, 0.02], 32, 25, 20260101);
        let front = pareto_front(&out.population);
        assert!(out.polish.anchors_polished && out.polish.endpoint_verified);
        assert!(front.iter().all(|e| e.cv == 0.0));
        let (min_neg_mp, _) = best_front_values(&front, 0);
        let (min_ms, _) = best_front_values(&front, 1);
        assert!((-min_neg_mp - 3241.437).abs() / 3241.437 <= 1e-3, "max propellant {}", -min_neg_mp);
        assert!((min_ms - 142.252).abs() / 142.252 <= 1e-3, "min structural mass {min_ms}");
        let pts: Vec<Vec<f64>> = front.iter().map(|e| e.f.clone()).collect();
        let (reference, valid) = effective_reference(&pts, &[0.0, 0.0]);
        assert!(valid, "legacy zero references must be conservatively repaired: {reference:?}");
        assert!(hypervolume(&pts, &reference).unwrap() > 0.0);
    }

    #[test]
    fn p0_heater_continuation_reaches_low_temperature_audit_endpoint() {
        let mut f = heater_audit_like;
        let out = nsga2_polished_with_report(&mut f, &[700.0, 0.2], &[1800.0, 3.0], 32, 25, 20260101);
        let front = pareto_front(&out.population);
        assert!(out.polish.anchors_polished && out.polish.endpoint_verified);
        assert!(front.iter().all(|e| e.cv == 0.0));
        let (min_neg_t, _) = best_front_values(&front, 0);
        let high_t = -min_neg_t;
        let high = front
            .iter()
            .min_by(|a, b| a.f[0].partial_cmp(&b.f[0]).unwrap_or(std::cmp::Ordering::Equal))
            .expect("non-empty front");
        let low = front
            .iter()
            .min_by(|a, b| b.f[0].partial_cmp(&a.f[0]).unwrap_or(std::cmp::Ordering::Equal))
            .expect("non-empty front");
        let low_t = -low.f[0];
        assert!((high_t - 1800.0).abs() / 1800.0 <= 2e-3, "high-T {high_t}");
        assert!((high.f[1] - 1.958333).abs() / 1.958333 <= 5e-3, "high-T area {}", high.f[1]);
        assert!((low_t - 762.276).abs() / 762.276 <= 5e-3, "low-T {low_t}");
        assert!((low.f[1] - 0.555556).abs() / 0.555556 <= 5e-3, "low-T area {}", low.f[1]);
        let pts: Vec<Vec<f64>> = front.iter().map(|e| e.f.clone()).collect();
        let (reference, valid) = effective_reference(&pts, &[f64::NAN, f64::NAN]);
        assert!(valid);
        assert!(hypervolume(&pts, &reference).unwrap() > 0.0);
    }

    /// Positive random problems: monomial objectives, sums of two monomials as upper limits, feasible at x = 1.
    fn monomial_problem(seed: u64, d: usize) -> impl Fn(&[f64]) -> (Vec<f64>, f64) {
        // libm, so every platform walks the same search path
        let mono = |c: f64, e: &[f64], x: &[f64]| e.iter().zip(x).fold(c, |a, (e, x)| a * libm::pow(*x, *e));
        let mut r = SplitMix64(seed);
        let pick = |r: &mut SplitMix64| [-2.0, -1.0, 0.0, 1.0, 2.0][r.below(5)];
        let obj: Vec<Vec<f64>> = (0..2).map(|_| (0..d).map(|_| pick(&mut r)).collect()).collect();
        let cons: Vec<(Vec<(f64, Vec<f64>)>, f64)> = (0..3)
            .map(|_| {
                let terms: Vec<(f64, Vec<f64>)> = (0..2)
                    .map(|_| (0.2 + r.next_f64(), (0..d).map(|_| pick(&mut r)).collect()))
                    .collect();
                let ones = vec![1.0; d];
                let at: f64 = terms.iter().map(|(c, e)| mono(*c, e, &ones)).sum();
                (terms, at * (1.05 + 0.6 * r.next_f64()))
            })
            .collect();
        move |x: &[f64]| {
            let f = vec![-mono(1.0, &obj[0], x), mono(1.0, &obj[1], x)];
            let cv = cons
                .iter()
                .map(|(t, lim)| ((t.iter().map(|(c, e)| mono(*c, e, x)).sum::<f64>() - lim) / lim).max(0.0))
                .sum();
            (f, cv)
        }
    }

    /// Curved limits meeting in 4 and 5 variables: the three-restart check could not settle these fronts. The bound is the
    /// best first objective found by 3,000,000 independent uniform samples; a verified endpoint must not be worse.
    #[test]
    fn curved_constraint_fronts_settle_on_verified_endpoints() {
        for (seed, d, sampled) in [(24004u64, 4usize, -3.784388), (15005, 5, -3.430622), (3005, 5, -170.776578)] {
            let problem = monomial_problem(seed, d);
            let mut f = |x: &[f64]| problem(x);
            let out = nsga2_polished_with_report(&mut f, &vec![0.4; d], &vec![2.5; d], 48, 60, 42);
            assert!(out.polish.anchors_polished && out.polish.endpoint_verified, "{seed} not verified");
            assert!(out.polish.anchor_values[0] <= sampled, "{seed}: {}", out.polish.anchor_values[0]);
            for design in &out.polish.anchor_designs {
                assert_eq!(problem(design).1, 0.0, "{seed}: infeasible endpoint");
            }
        }
    }

    /// One variable (`t`) moves only the first objective, and the second is fixed on curves in the other two: the sampled
    /// front must lie on the true one.
    #[test]
    fn polished_front_carries_no_excess_on_a_one_sided_variable() {
        let area = |r: f64, h: f64| 2.0 * std::f64::consts::PI * r * h + std::f64::consts::PI * r * r;
        let mut f = |x: &[f64]| {
            let (r, h, t) = (x[0], x[1], x[2]);
            let mass = 2700.0 * t * (2.0 * std::f64::consts::PI * r * h + 2.0 * std::f64::consts::PI * r * r);
            let temperature = 300.0 + 3.0 / area(r, h);
            let thin = (0.025 * r - t).max(0.0) / 0.025;
            (vec![mass, temperature], thin)
        };
        let out = nsga2_polished_with_report(&mut f, &[0.04, 0.10, 0.002], &[0.15, 0.40, 0.008], 48, 60, 7);
        let front = pareto_front(&out.population);
        assert!(front.len() >= 20, "front of {} points", front.len());
        // best mass for a given area: scan the radius, H follows from the area, t sits on its floor
        let best = |a: f64| {
            (0..=4000)
                .filter_map(|i| {
                    let r = 0.04 + 0.11 * i as f64 / 4000.0;
                    let h = (a - std::f64::consts::PI * r * r) / (2.0 * std::f64::consts::PI * r);
                    let t = (0.025 * r).max(0.002);
                    (0.10..=0.40).contains(&h).then(|| {
                        2700.0 * t * (2.0 * std::f64::consts::PI * r * h + 2.0 * std::f64::consts::PI * r * r)
                    })
                })
                .fold(f64::INFINITY, f64::min)
        };
        let worst = front
            .iter()
            .map(|e| e.f[0] / best(area(e.x[0], e.x[1])) - 1.0)
            .fold(0.0, f64::max);
        assert!(worst < 1e-3, "worst excess mass {worst}");
    }

    #[test]
    fn polished_front_is_tight_when_every_variable_is_shared() {
        // two distances to opposite corners: the true front is sqrt(f1) + sqrt(f2) = sqrt(d)
        let mut f = |x: &[f64]| {
            let near: f64 = x.iter().map(|v| v * v).sum();
            let far: f64 = x.iter().map(|v| (v - 1.0) * (v - 1.0)).sum();
            (vec![near, far], 0.0)
        };
        let out = nsga2_polished_with_report(&mut f, &[0.0; 3], &[1.0; 3], 48, 60, 11);
        let worst = pareto_front(&out.population)
            .iter()
            .map(|e| (e.f[0].sqrt() + e.f[1].sqrt()) / 3f64.sqrt() - 1.0)
            .fold(0.0, f64::max);
        assert!(worst < 1e-3, "worst excess {worst}");
    }

    #[test]
    fn a_single_objective_optimum_on_a_curved_constraint_is_reached() {
        // thin-walled tank: mass falls along the volume constraint towards the longest, thinnest-radius corner
        let mass = |r: f64, l: f64, t: f64| {
            2700.0 * (2.0 * std::f64::consts::PI * r * l + 2.0 * std::f64::consts::PI * r * r) * t
        };
        let mut f = |x: &[f64]| {
            let (r, l, t) = (x[0], x[1], x[2]);
            let cv = ((0.05 - std::f64::consts::PI * r * r * l) / 0.05).max(0.0)
                + ((2.0e6 * r / t - 150.0e6) / 150.0e6).max(0.0);
            (vec![mass(r, l, t)], cv)
        };
        let r = (0.05 / (2.0 * std::f64::consts::PI)).sqrt();
        let truth = mass(r, 2.0, 2.0e6 * r / 150.0e6);
        for seed in [1, 11, 42] {
            let out = nsga2_polished_with_report(&mut f, &[0.05, 0.1, 0.001], &[0.6, 2.0, 0.02], 48, 40, seed);
            let got = pareto_front(&out.population)
                .iter()
                .map(|e| e.f[0])
                .fold(f64::INFINITY, f64::min);
            assert!(got / truth - 1.0 < 1e-3, "seed {seed}: {got} against {truth}");
            assert_eq!(out.polish.anchor_values, vec![got], "seed {seed}: the diagnostics report the optimum");
        }
    }

    /// An enclosure: coolest design at a box face, on the stiffness floor, where the temperature is far flatter than the
    /// mass and does not depend on the wall thickness at all.
    fn enclosure(x: &[f64], limit: f64) -> (Vec<f64>, f64) {
        let (r, h, t) = (x[0], x[1], x[2]);
        let area = 2.0 * std::f64::consts::PI * r * h + std::f64::consts::PI * r * r;
        let (mut lo, mut hi) = (300.0f64, 2000.0f64);
        for _ in 0..80 {
            let mid = 0.5 * (lo + hi);
            let radiated = 0.85 * 5.670374419e-8 * (mid.powi(4) - 300f64.powi(4));
            if area * (1.42 * (mid - 300.0).powf(1.25) + radiated) > 120.0 { hi = mid } else { lo = mid }
        }
        let temperature = 0.5 * (lo + hi);
        let mass = 2700.0 * t * (2.0 * std::f64::consts::PI * r * h + 2.0 * std::f64::consts::PI * r * r);
        let cv = (temperature - limit).max(0.0) / limit + (mass - 6.0).max(0.0) / 6.0 + (0.025 - t / r).max(0.0);
        (vec![mass, temperature], cv)
    }

    #[test]
    fn a_front_keeps_its_extreme_where_one_objective_is_flat() {
        let pi = std::f64::consts::PI;
        // (tallest cylinder, temperature limit): the mass limit ends the tall one, the box corner the short one
        for (tall, limit) in [(0.6, 365.0), (0.4, 380.0)] {
            let stiff = |r: f64| 2700.0 * 0.025 * r * (2.0 * pi * r * tall + 2.0 * pi * r * r);
            let (mut lo, mut hi) = (0.04f64, 0.15f64);
            for _ in 0..80 {
                let r = 0.5 * (lo + hi);
                if stiff(r) > 6.0 { hi = r } else { lo = r }
            }
            let coolest = enclosure(&[lo, tall, 0.025 * lo], limit).0[1];
            // least mass for a given area: scan the radius, H follows from the area, t sits on its floor
            let least = |a: f64| {
                (0..=20000)
                    .filter_map(|i| {
                        let r = 0.04 + 0.11 * i as f64 / 20000.0;
                        let h = (a - pi * r * r) / (2.0 * pi * r);
                        let t = (0.025 * r).max(0.002);
                        (0.10 - 1e-9..=tall + 1e-9).contains(&h).then(|| 2700.0 * t * (2.0 * pi * r * h + 2.0 * pi * r * r))
                    })
                    .fold(f64::INFINITY, f64::min)
            };
            for seed in [20260101, 7, 99] {
                let mut f = |x: &[f64]| enclosure(x, limit);
                let out = nsga2_polished_with_report(&mut f, &[0.04, 0.10, 0.002], &[0.15, tall, 0.008], 32, 25, seed);
                let front = pareto_front(&out.population);
                let end = front.iter().map(|e| e.f[1]).fold(f64::INFINITY, f64::min);
                assert!(end - coolest < 2e-4 * coolest, "{tall} seed {seed}: ends at {end}, {coolest} is attainable");
                assert_eq!(out.polish.anchor_values[1], end, "{tall} seed {seed}");
                let excess = front
                    .iter()
                    .map(|e| e.f[0] / least(2.0 * pi * e.x[0] * e.x[1] + pi * e.x[0] * e.x[0]) - 1.0)
                    .fold(0.0, f64::max);
                println!("{tall} seed {seed}: end {end} of {coolest}, worst excess {excess}");
                assert!(excess.is_finite() && excess < 1e-4, "{tall} seed {seed}: worst excess mass {excess}");
            }
        }
    }
}
