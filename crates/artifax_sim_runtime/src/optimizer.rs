//! Deterministic design-space exploration: SplitMix64, Latin hypercube, constrained NSGA-II, Nelder-Mead, projected
//! L-BFGS and exact dominated hypervolume (2-D and 3-D). All objectives are in minimisation form.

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
    pub f: Vec<f64>,  // minimisation form
    pub cv: f64,      // total constraint + domain violation (0 = feasible and certified)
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
        idx.sort_by(|&a, &b| pop[a].f[k].partial_cmp(&pop[b].f[k]).unwrap_or(std::cmp::Ordering::Equal).then(a.cmp(&b)));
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
        let cv = if f.iter().any(|v| !v.is_finite()) || cv.is_nan() { f64::INFINITY } else { cv };
        Evaluated { x, f, cv, rank: 0, crowd: 0.0 }
    };
    let mut init: Vec<Vec<f64>> = seeds
        .iter()
        .take(n / 2)
        .map(|s| s.iter().enumerate().map(|(j, v)| v.clamp(lo[j], hi[j])).collect())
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
                if better(&pop[a], &pop[b]) { a } else { b }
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
                f.sort_by(|&a, &b| pop[b].crowd.partial_cmp(&pop[a].crowd).unwrap_or(std::cmp::Ordering::Equal).then(a.cmp(&b)));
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
            out.push((0..d).map(|j| if mask >> j & 1 == 1 { hi[j] } else { lo[j] }).collect());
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

/// Multi-objective optimiser used by the simulator: boundary-seeded NSGA-II, an archive of every feasible point it
/// evaluates, and a deterministic Tchebycheff scalarised Nelder-Mead polish of the archive's non-dominated set. The polish
/// closes the gap a fixed-size population leaves along an active constraint boundary. Single-objective problems skip it
/// (the caller refines those directly).
pub fn nsga2_polished<F: FnMut(&[f64]) -> (Vec<f64>, f64)>(
    eval: &mut F,
    lo: &[f64],
    hi: &[f64],
    pop_size: usize,
    generations: usize,
    seed: u64,
) -> Vec<Evaluated> {
    let archive: std::cell::RefCell<Vec<Evaluated>> = std::cell::RefCell::new(Vec::new());
    let mut rec = |x: &[f64]| {
        let (f, cv) = eval(x);
        if cv == 0.0 && f.iter().all(|v| v.is_finite()) {
            let mut a = archive.borrow_mut();
            a.push(Evaluated { x: x.to_vec(), f: f.clone(), cv, rank: 0, crowd: 0.0 });
            if a.len() > 4096 {
                let kept = pareto_front(&a);
                *a = kept;
            }
        }
        (f, cv)
    };
    let seeds = boundary_seeds(lo, hi);
    let mut pop = nsga2_seeded(&mut rec, lo, hi, pop_size, generations, seed, &seeds);
    let m = pop.first().map(|e| e.f.len()).unwrap_or(0);
    if m >= 2 && generations > 0 {
        let weights = tchebycheff_weights(m);
        for _round in 0..2 {
            let front = pareto_front(&archive.borrow());
            if front.len() < 2 {
                break;
            }
            let ideal: Vec<f64> = (0..m).map(|k| front.iter().map(|e| e.f[k]).fold(f64::INFINITY, f64::min)).collect();
            let nadir: Vec<f64> = (0..m).map(|k| front.iter().map(|e| e.f[k]).fold(f64::NEG_INFINITY, f64::max)).collect();
            let span: Vec<f64> = (0..m).map(|k| (nadir[k] - ideal[k]).abs().max(1e-300)).collect();
            for w in &weights {
                let scal = |f: &[f64]| -> f64 {
                    let mut worst = f64::NEG_INFINITY;
                    let mut sum = 0.0;
                    for k in 0..m {
                        let t = (f[k] - ideal[k]) / span[k];
                        worst = worst.max(w[k] * t);
                        sum += t;
                    }
                    worst + 1e-3 * sum
                };
                let start = front
                    .iter()
                    .min_by(|a, b| scal(&a.f).partial_cmp(&scal(&b.f)).unwrap_or(std::cmp::Ordering::Equal))
                    .cloned();
                if let Some(s0) = start {
                    let mut obj = |x: &[f64]| {
                        let (f, cv) = rec(x);
                        if cv > 0.0 || f.iter().any(|v| !v.is_finite()) { f64::INFINITY } else { scal(&f) }
                    };
                    let _ = nelder_mead(&mut obj, &s0.x, lo, hi, 160);
                }
            }
        }
    }
    let front = pareto_front(&archive.into_inner());
    pop.extend(thin_front(front, FRONT_CAP));
    pop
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
    let lo: Vec<f64> = (0..m).map(|k| front.iter().map(|e| e.f[k]).fold(f64::INFINITY, f64::min)).collect();
    let hi: Vec<f64> = (0..m).map(|k| front.iter().map(|e| e.f[k]).fold(f64::NEG_INFINITY, f64::max)).collect();
    let norm = |e: &Evaluated, k: usize| (e.f[k] - lo[k]) / (hi[k] - lo[k]).abs().max(1e-300);
    let dist = |a: usize, b: usize| -> f64 { (0..m).map(|k| (norm(&front[a], k) - norm(&front[b], k)).powi(2)).sum::<f64>() };
    let mut chosen: Vec<usize> = Vec::with_capacity(cap);
    for k in 0..m {
        let i = (0..front.len())
            .min_by(|&a, &b| front[a].f[k].partial_cmp(&front[b].f[k]).unwrap_or(std::cmp::Ordering::Equal))
            .unwrap_or(0);
        if !chosen.contains(&i) {
            chosen.push(i);
        }
    }
    let mut nearest: Vec<f64> = (0..front.len()).map(|i| chosen.iter().map(|&c| dist(i, c)).fold(f64::INFINITY, f64::min)).collect();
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
        for i in 0..=10 {
            let a = i as f64 / 10.0;
            out.push(vec![(a).max(0.02), (1.0 - a).max(0.02)]);
        }
    } else {
        let steps = 4usize;
        for i in 0..=steps {
            for j in 0..=(steps - i) {
                let mut w = vec![0.02f64; m];
                w[0] = (i as f64 / steps as f64).max(0.02);
                w[1] = (j as f64 / steps as f64).max(0.02);
                w[2] = ((steps - i - j) as f64 / steps as f64).max(0.02);
                out.push(w);
            }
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
    match m {
        1 => Some(pts.iter().map(|p| reference[0] - p[0]).fold(0.0, f64::max)),
        2 => Some(hv2(&pts, reference)),
        3 => {
            let mut sorted = pts.clone();
            sorted.sort_by(|a, b| a[2].partial_cmp(&b[2]).unwrap_or(std::cmp::Ordering::Equal));
            let mut vol = 0.0;
            for i in 0..sorted.len() {
                let z_next = if i + 1 < sorted.len() { sorted[i + 1][2] } else { reference[2] };
                let dz = z_next - sorted[i][2];
                if dz > 0.0 {
                    let slice: Vec<Vec<f64>> = sorted[..=i].iter().map(|p| vec![p[0], p[1]]).collect();
                    vol += hv2(&slice, &reference[..2]) * dz;
                }
            }
            Some(vol)
        }
        _ => None,
    }
}

fn hv2(points: &[Vec<f64>], r: &[f64]) -> f64 {
    let mut pts: Vec<(f64, f64)> = points.iter().map(|p| (p[0], p[1])).collect();
    pts.sort_by(|a, b| a.0.partial_cmp(&b.0).unwrap_or(std::cmp::Ordering::Equal).then(a.1.partial_cmp(&b.1).unwrap_or(std::cmp::Ordering::Equal)));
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
pub fn nelder_mead<F: FnMut(&[f64]) -> f64>(f: &mut F, x0: &[f64], lo: &[f64], hi: &[f64], max_evals: usize) -> (Vec<f64>, f64) {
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
        if v.is_nan() { f64::INFINITY } else { v }
    };
    simplex.push((x0.to_vec(), fx(x0, &mut evals)));
    for j in 0..d {
        let mut x = x0.to_vec();
        let step = 0.05 * (hi[j] - lo[j]);
        x[j] = if x[j] + step <= hi[j] { x[j] + step } else { x[j] - step };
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
pub fn lbfgs_box<F: FnMut(&[f64]) -> f64>(f: &mut F, x0: &[f64], lo: &[f64], hi: &[f64], max_iters: usize) -> (Vec<f64>, f64) {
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
            let gamma = s.iter().zip(y).map(|(a, b)| a * b).sum::<f64>() / y.iter().map(|v| v * v).sum::<f64>();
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
            let mut bins: Vec<usize> = pts.iter().map(|p| ((p[j] - [0.0, 10.0][j]) / [1.0, 10.0][j] * 16.0) as usize).collect();
            bins.sort_unstable();
            assert_eq!(bins, (0..16).collect::<Vec<_>>());
        }
    }

    #[test]
    fn hypervolume_exact_2d_3d() {
        let hv = hypervolume(&[vec![1.0, 3.0], vec![2.0, 2.0], vec![3.0, 1.0]], &[4.0, 4.0]).unwrap();
        assert!((hv - 6.0).abs() < 1e-12);
        let hv3 = hypervolume(&[vec![1.0, 1.0, 1.0]], &[2.0, 2.0, 2.0]).unwrap();
        assert!((hv3 - 1.0).abs() < 1e-12);
        let hv3b = hypervolume(&[vec![0.0, 1.0, 1.0], vec![1.0, 0.0, 1.0]], &[2.0, 2.0, 2.0]).unwrap();
        assert!((hv3b - 3.0).abs() < 1e-12);
        assert!(hypervolume(&[vec![0.0; 4]], &[1.0; 4]).is_none());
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
        let range = 4.0e5 * (0.6 * d * l.sqrt()) / (power / 100.0 + 0.3 * v) * (1.0 - 0.08 * mass / 40.0);
        (vec![mass, -range], (power - 90.0).max(0.0))
    }

    #[test]
    fn moo_hv_matches_brute_force_on_smooth_3var_problem() {
        let (lo, hi) = ([1.2, 0.15, 1.0], [4.5, 0.45, 3.0]);
        let reference = [60.0, 0.0];
        // brute force over a fine grid
        let n = 60usize;
        let mut cloud: Vec<Vec<f64>> = Vec::new();
        for i in 0..n { for j in 0..n { for k in 0..n {
            let x = [lo[0] + (hi[0] - lo[0]) * i as f64 / (n - 1) as f64,
                     lo[1] + (hi[1] - lo[1]) * j as f64 / (n - 1) as f64,
                     lo[2] + (hi[2] - lo[2]) * k as f64 / (n - 1) as f64];
            let (f, cv) = hull_like(&x);
            if cv == 0.0 { cloud.push(f); }
        }}}
        let brute = hypervolume(&cloud, &reference).unwrap();
        // every seed, not one lucky one: the polish must make the result seed-robust
        for seed in [1u64, 2, 3, 20260101] {
            let mut f = hull_like;
            let pop = nsga2_polished(&mut f, &lo, &hi, 32, 25, seed);
            let front: Vec<Vec<f64>> = pareto_front(&pop).iter().map(|e| e.f.clone()).collect();
            let ratio = hypervolume(&front, &reference).unwrap() / brute;
            assert!(ratio >= 0.99, "seed {seed}: hv ratio {ratio}");
            assert!(ratio <= 1.01, "seed {seed}: cannot beat the brute-force grid by more than its resolution: {ratio}");
            assert!(front.len() <= 2 * FRONT_CAP, "seed {seed}: front stays bounded ({})", front.len());
        }
    }
}
