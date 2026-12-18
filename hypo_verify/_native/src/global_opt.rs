//! Certified global maximisation of a smooth expression over a box by pure-Rust interval branch-and-bound.
//!
//! No external solver: the enclosure reuses the outward-rounded `IntervalF64` evaluator and the symbolic Jacobian from
//! `adjoint.rs` (natural extension intersected with the mean-value/centred form). The result is a rigorous bracket
//! `lower <= max f <= upper`; `converged` only when `upper - lower <= abs_tol`. A minimum is the maximum of `-f`
//! (negated on the Python side), so `global_min` shares this kernel.

use std::cmp::Reverse;
use std::collections::BinaryHeap;
use std::time::{Duration, Instant};

use ordered_float::OrderedFloat;
use serde::Serialize;

use crate::holographic_hin::CselExpr;
use crate::adjoint::{
    certificate_jacobian_with_deadline, eval_interval_with_deadline, interval_env, next_down_compat,
    parse_certificate_expressions, IntervalF64,
};

#[derive(Debug, Serialize)]
pub struct GlobalMaxResult {
    /// Rigorous lower bound of the true maximum (outward-rounded value at the best sampled point).
    pub lower: f64,
    /// Rigorous upper bound of the true maximum (largest enclosure bound among unresolved boxes).
    pub upper: f64,
    pub converged: bool,
    pub budget_exhausted: bool,
    pub boxes_evaluated: usize,
    pub argmax: Vec<f64>,
    pub symbols: Vec<String>,
}

struct Node {
    upper: f64,
    boxes: Vec<IntervalF64>,
}

fn upper_bound(
    expr: &CselExpr,
    deriv: &[CselExpr],
    symbols: &[String],
    bx: &[IntervalF64],
    deadline: Instant,
) -> Result<f64, String> {
    let env = interval_env(symbols, bx);
    let natural = eval_interval_with_deadline(expr, &env, Some(deadline))?.hi;
    let mid: Vec<IntervalF64> = bx.iter().map(|iv| IntervalF64::point(0.5 * iv.lo + 0.5 * iv.hi)).collect();
    let mut centred = eval_interval_with_deadline(expr, &interval_env(symbols, &mid), Some(deadline))?;
    for (j, d) in deriv.iter().enumerate() {
        let dj = eval_interval_with_deadline(d, &env, Some(deadline))?;
        centred = centred.add(dj.mul(bx[j].sub(mid[j])));
    }
    Ok(natural.min(centred.hi))
}

/// `expr_json` is a `CselExpr` JSON over symbols that map lexicographically (or `x0..x{n-1}`) to the box coordinates.
pub fn certified_global_max(
    expr_json: &str,
    box_lo: &[f64],
    box_hi: &[f64],
    abs_tol: f64,
    max_boxes: usize,
    budget_ms: u64,
) -> Result<GlobalMaxResult, String> {
    let n = box_lo.len();
    if n == 0 || n > 16 || box_hi.len() != n || !abs_tol.is_finite() || abs_tol <= 0.0 || expr_json.len() > 65536
        || box_lo.iter().zip(box_hi).any(|(l, h)| !l.is_finite() || !h.is_finite() || l > h)
    {
        return Err("invalid global optimisation box or tolerance".into());
    }
    let deadline = Instant::now() + Duration::from_millis(budget_ms.clamp(1, 60_000));
    let (exprs, symbols) = parse_certificate_expressions(&[expr_json.to_string()], n)?;
    let deriv = certificate_jacobian_with_deadline(&exprs, &symbols, Some(deadline))?;
    let expr = &exprs[0];
    let root: Vec<IntervalF64> = box_lo.iter().zip(box_hi).map(|(l, h)| IntervalF64 { lo: *l, hi: *h }).collect();

    let mut heap: BinaryHeap<(OrderedFloat<f64>, Reverse<usize>)> = BinaryHeap::new();
    let mut store: Vec<Option<Node>> = Vec::new();
    let mut leaves_upper = f64::NEG_INFINITY; // boxes that can no longer be split in f64
    let mut lower = f64::NEG_INFINITY;
    let mut argmax: Vec<f64> = root.iter().map(|iv| 0.5 * iv.lo + 0.5 * iv.hi).collect();
    let mut evaluated = 0usize;

    let push = |store: &mut Vec<Option<Node>>, heap: &mut BinaryHeap<(OrderedFloat<f64>, Reverse<usize>)>, node: Node| {
        heap.push((OrderedFloat(node.upper), Reverse(store.len())));
        store.push(Some(node));
    };
    let u0 = upper_bound(expr, &deriv[0], &symbols, &root, deadline)?;
    evaluated += 1;
    push(&mut store, &mut heap, Node { upper: u0, boxes: root });

    let mut exhausted = false;
    while let Some((top, Reverse(idx))) = heap.pop() {
        let node = store[idx].take().expect("node present");
        let global_upper = top.0.max(leaves_upper);
        // Candidate lower bound from the midpoint of the most promising box.
        let mid: Vec<f64> = node.boxes.iter().map(|iv| 0.5 * iv.lo + 0.5 * iv.hi).collect();
        let mid_iv: Vec<IntervalF64> = mid.iter().map(|m| IntervalF64::point(*m)).collect();
        if let Ok(v) = eval_interval_with_deadline(expr, &interval_env(&symbols, &mid_iv), Some(deadline)) {
            if v.lo.is_finite() && v.lo > lower {
                lower = v.lo;
                argmax = mid.clone();
            }
        }
        if global_upper - lower <= abs_tol {
            heap.push((top, Reverse(idx)));
            store[idx] = Some(node);
            break;
        }
        if evaluated >= max_boxes || Instant::now() >= deadline {
            exhausted = true;
            heap.push((top, Reverse(idx)));
            store[idx] = Some(node);
            break;
        }
        if node.upper < lower {
            continue; // cannot contain the maximum
        }
        let split = (0..n)
            .max_by(|&i, &j| {
                (node.boxes[i].hi - node.boxes[i].lo).total_cmp(&(node.boxes[j].hi - node.boxes[j].lo)).then(j.cmp(&i))
            })
            .unwrap();
        let c = 0.5 * node.boxes[split].lo + 0.5 * node.boxes[split].hi;
        if !(c > node.boxes[split].lo && c < node.boxes[split].hi) {
            leaves_upper = leaves_upper.max(node.upper);
            continue;
        }
        for side in 0..2 {
            let mut child = node.boxes.clone();
            if side == 0 { child[split].hi = c } else { child[split].lo = c }
            let u = match upper_bound(expr, &deriv[0], &symbols, &child, deadline) {
                Ok(u) => u.min(node.upper),
                Err(e) if Instant::now() >= deadline => {
                    let _ = e;
                    exhausted = true;
                    node.upper
                }
                Err(e) => return Err(e),
            };
            evaluated += 1;
            push(&mut store, &mut heap, Node { upper: u, boxes: child });
        }
        if exhausted { break; }
    }
    let heap_top = heap.peek().map(|(u, _)| u.0).unwrap_or(f64::NEG_INFINITY);
    let upper = heap_top.max(leaves_upper).max(lower);
    let converged = upper - lower <= abs_tol;
    Ok(GlobalMaxResult {
        lower: if lower.is_finite() { next_down_compat(lower).min(lower) } else { lower },
        upper,
        converged,
        budget_exhausted: exhausted && !converged,
        boxes_evaluated: evaluated,
        argmax,
        symbols,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn brackets_the_maximum_of_a_concave_parabola() {
        // f(x0) = 1 - (x0 - 0.3)^2, max 1.0 at 0.3 on [-1, 2].
        let sym = || CselExpr::Symbol { name: "x0".into() };
        let lit = |v: f64| CselExpr::Literal { value: v };
        let bin = |op: &str, l: CselExpr, r: CselExpr| CselExpr::Binary { op: op.into(), left: Box::new(l), right: Box::new(r) };
        let d = || bin("-", sym(), lit(0.3));
        let e = serde_json::to_string(&bin("-", lit(1.0), bin("*", d(), d()))).unwrap();
        let r = certified_global_max(&e, &[-1.0], &[2.0], 1e-6, 100_000, 5_000);
        match r {
            Ok(r) => {
                assert!(r.lower <= 1.0 && r.upper >= 1.0, "bracket must contain the true max: {r:?}");
                assert!(r.converged, "{r:?}");
                assert!((r.argmax[0] - 0.3).abs() < 1e-2);
            }
            Err(e) => panic!("{e}"),
        }
    }

    #[test]
    fn rejects_invalid_boxes() {
        assert!(certified_global_max("{}", &[1.0], &[0.0], 1e-3, 10, 10).is_err());
        assert!(certified_global_max("{}", &[0.0], &[1.0], 0.0, 10, 10).is_err());
    }
}
