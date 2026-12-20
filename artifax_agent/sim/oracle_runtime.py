"""Pure-Python reference simulator runtime (stdlib only). Copied verbatim into every generated oracle package.

It mirrors crates/artifax_sim_runtime/src/{math_ops,scc_solver,ode,system}.rs operation for operation so the
32-point differential check can hold the native simulator to 1e-11 (algebraic) / 1e-8 (SCC, ODE). artifax-agent never
imports this module in-process: the oracle always runs as a separate sandboxed interpreter.
"""
from __future__ import annotations

import json
import math
import sys

NAN = float("nan")
INF = float("inf")


# ------------------------------------------------------------------------------------------ IEEE intrinsics
def _nan(*xs):
    return any(x != x for x in xs)


def min(a, b):  # noqa: A001 - mirrors math_ops::min
    return NAN if _nan(a, b) else (a if a <= b else b)


def max(a, b):  # noqa: A001
    return NAN if _nan(a, b) else (a if a >= b else b)


def clamp(x, lo, hi):
    return min(hi, max(lo, x))


def step(x):
    return NAN if _nan(x) else (1.0 if x >= 0.0 else 0.0)


def abs(x):  # noqa: A001
    return math.fabs(x)


def div(a, b):
    try:
        return a / b
    except ZeroDivisionError:
        if _nan(a) or a == 0.0:
            return NAN
        return math.copysign(INF, a) * math.copysign(1.0, b)


def _odd_int(b):
    return math.isfinite(b) and b == math.floor(b) and int(b) % 2 == 1


def pow(a, b):  # noqa: A001
    try:
        return math.pow(a, b)
    except OverflowError:
        return -INF if (a < 0 and _odd_int(b)) else INF
    except ValueError:
        if a == 0.0 and b < 0:
            return math.copysign(INF, a) if _odd_int(b) else INF
        return NAN


def _guard(fn, x):
    try:
        return fn(x)
    except OverflowError:
        return INF
    except ValueError:
        return NAN


def exp(x):
    return _guard(math.exp, x)


def ln(x):
    if _nan(x) or x < 0:
        return NAN
    return -INF if x == 0 else math.log(x)


log = ln


def log10(x):
    if _nan(x) or x < 0:
        return NAN
    return -INF if x == 0 else math.log10(x)


def sqrt(x):
    return NAN if (_nan(x) or x < 0) else math.sqrt(x)


def sin(x):
    return _guard(math.sin, x)


def cos(x):
    return _guard(math.cos, x)


def tan(x):
    return _guard(math.tan, x)


def sinh(x):
    try:
        return math.sinh(x)
    except OverflowError:
        return math.copysign(INF, x)


def cosh(x):
    return _guard(math.cosh, x)


def tanh(x):
    return math.tanh(x)


def erf(x):
    return math.erf(x)


def erfc(x):
    return 1.0 - math.erf(x)


def normal_cdf(x):
    return 0.5 * (1.0 + math.erf(div(x, math.sqrt(2.0))))


norm_cdf = normal_cdf


def logistic_sigmoid(x):
    return div(1.0, 1.0 + exp(-x))


def kl_term(p, q):
    return p * ln(div(p, q))


def hill_eq(x, k, n):
    xn = pow(x, n)
    return div(xn, pow(k, n) + xn)


def michaelis_menten(s, vmax, km):
    return div(vmax * s, km + s)


def _tri(cond, a, b):
    return NAN if _nan(a, b) else (1.0 if cond else 0.0)


def cmp_lt(a, b):
    return _tri(a < b, a, b)


def cmp_le(a, b):
    return _tri(a <= b, a, b)


def cmp_gt(a, b):
    return _tri(a > b, a, b)


def cmp_ge(a, b):
    return _tri(a >= b, a, b)


def cmp_eq(a, b):
    return _tri(a == b, a, b)


def cmp_ne(a, b):
    return _tri(a != b, a, b)


def p_and(a, b):
    return NAN if _nan(a, b) else (1.0 if (a != 0.0 and b != 0.0) else 0.0)


def p_or(a, b):
    return NAN if _nan(a, b) else (1.0 if (a != 0.0 or b != 0.0) else 0.0)


def p_not(a):
    return NAN if _nan(a) else (0.0 if a != 0.0 else 1.0)


def implies(a, b):
    return p_or(p_not(a), b)


def select(p, a, b):
    return NAN if _nan(p) else (a if p != 0.0 else b)


# ---------------------------------------------------------------------------------------------- solvers
P = dict(max_newton_iters=40, residual_tol=1e-12, min_damping_lambda=1.0 / 1024.0, max_cond_threshold=1e10,
         anderson_depth=5, anderson_max_iters=80, anderson_beta=0.5)


class SolveFailure(Exception):
    def __init__(self, kind):
        super().__init__(kind)
        self.kind = kind  # Diverged | Singular | NonFinite


def norm_inf(v):
    m = 0.0
    for x in v:
        if x != x:
            return NAN
        m = m if m >= math.fabs(x) else math.fabs(x)
    return m


def _norm2(v):
    return math.sqrt(sum(x * x for x in v))


class Lu:
    def __init__(self, a, n):
        a = list(a)
        piv = list(range(n))
        scale = 0.0
        for x in a:
            if x != x:
                scale = NAN
                break
            scale = scale if scale >= math.fabs(x) else math.fabs(x)
        if not math.isfinite(scale) or scale == 0.0:
            raise SolveFailure("Singular")
        for k in range(n):
            p, best = k, math.fabs(a[k * n + k])
            for i in range(k + 1, n):
                v = math.fabs(a[i * n + k])
                if v > best:
                    best, p = v, i
            if best <= scale * 1e-10:
                raise SolveFailure("Singular")
            if p != k:
                for j in range(n):
                    a[k * n + j], a[p * n + j] = a[p * n + j], a[k * n + j]
                piv[k], piv[p] = piv[p], piv[k]
            d = a[k * n + k]
            for i in range(k + 1, n):
                f = a[i * n + k] / d
                a[i * n + k] = f
                for j in range(k + 1, n):
                    a[i * n + j] -= f * a[k * n + j]
        self.n, self.a, self.piv = n, a, piv

    def solve(self, b):
        n, a = self.n, self.a
        x = [b[p] for p in self.piv]
        for i in range(n):
            for j in range(i):
                x[i] -= a[i * n + j] * x[j]
        for i in reversed(range(n)):
            for j in range(i + 1, n):
                x[i] -= a[i * n + j] * x[j]
            x[i] /= a[i * n + i]
        return x

    def cond1(self, orig):
        n = self.n
        anorm = 0.0
        for j in range(n):
            anorm = max(anorm, sum(math.fabs(orig[i * n + j]) for i in range(n)))
        inorm = 0.0
        for j in range(n):
            e = [0.0] * n
            e[j] = 1.0
            inorm = max(inorm, sum(math.fabs(c) for c in self.solve(e)))
        return anorm * inorm


def fd_jacobian(f, x, fx):
    n, m = len(x), len(fx)
    jac = [0.0] * (m * n)
    xp = list(x)
    for j in range(n):
        h = 6.055454452393343e-6 * (math.fabs(x[j]) if math.fabs(x[j]) > 1.0 else 1.0)
        xp[j] = x[j] + h
        fp = f(xp)
        xp[j] = x[j] - h
        fm = f(xp)
        xp[j] = x[j]
        for i in range(m):
            jac[i * n + j] = (fp[i] - fm[i]) / (2.0 * h)
    return jac


def deuflhard_newton(f, x0):
    n = len(x0)
    x = list(x0)
    fx = f(x)
    lam = 1.0
    for _ in range(P["max_newton_iters"]):
        r = norm_inf(fx)
        if r != r or not math.isfinite(r):
            raise SolveFailure("NonFinite")
        if r <= P["residual_tol"]:
            return x
        jac = fd_jacobian(f, x, fx)
        lu = Lu(jac, n)
        if lu.cond1(jac) > P["max_cond_threshold"]:
            raise SolveFailure("Singular")
        dx = lu.solve([-v for v in fx])
        dxn = _norm2(dx)
        if dxn == 0.0:
            raise SolveFailure("Diverged")
        lam = 1.0 if lam * 4.0 > 1.0 else lam * 4.0
        while True:
            xt = [a + lam * d for a, d in zip(x, dx)]
            ft = f(xt)
            nt = norm_inf(ft)
            if nt == nt and math.isfinite(nt):
                theta = _norm2(lu.solve([-v for v in ft])) / dxn
                if theta < 1.0 - lam / 4.0 or nt <= P["residual_tol"]:
                    x, fx = xt, ft
                    break
            lam *= 0.5
            if lam < P["min_damping_lambda"]:
                raise SolveFailure("Diverged")
    if norm_inf(fx) <= P["residual_tol"]:
        return x
    raise SolveFailure("Diverged")


def anderson(r, x0):
    n = len(x0)
    x = list(x0)
    xs, gs = [], []
    beta = P["anderson_beta"]
    for _ in range(P["anderson_max_iters"]):
        res = r(x)
        rn = norm_inf(res)
        if rn != rn or not math.isfinite(rn):
            raise SolveFailure("NonFinite")
        if rn <= P["residual_tol"]:
            return x
        xs.append(list(x))
        gs.append(list(res))
        if len(xs) > P["anderson_depth"] + 1:
            xs.pop(0)
            gs.pop(0)
        mk = len(xs) - 1
        nxt = [x[i] + beta * res[i] for i in range(n)]
        if mk > 0:
            df = [[gs[j + 1][i] - gs[j][i] for i in range(n)] for j in range(mk)]
            dxs = [[xs[j + 1][i] - xs[j][i] for i in range(n)] for j in range(mk)]
            ata = [0.0] * (mk * mk)
            atb = [0.0] * mk
            for a in range(mk):
                for b in range(mk):
                    ata[a * mk + b] = sum(df[a][i] * df[b][i] for i in range(n))
                ata[a * mk + a] *= 1.0 + 1e-10
                atb[a] = sum(df[a][i] * res[i] for i in range(n))
            try:
                gamma = Lu(ata, mk).solve(atb)
            except SolveFailure:
                gamma = None
            if gamma is not None:
                for i in range(n):
                    xa, fa = x[i], res[i]
                    for j in range(mk):
                        xa -= gamma[j] * dxs[j][i]
                        fa -= gamma[j] * df[j][i]
                    nxt[i] = xa + beta * fa
        x = nxt
    if norm_inf(r(x)) <= P["residual_tol"]:
        return x
    raise SolveFailure("Diverged")


def solve(f, x0):
    try:
        return deuflhard_newton(f, x0)
    except SolveFailure as e:
        if e.kind == "Singular":
            try:
                return anderson(f, x0)
            except SolveFailure:
                raise SolveFailure("Singular") from None
        return anderson(f, x0)


class OdeFailure(Exception):
    pass


def rk4(f, t0, t1, y0, steps):
    n = len(y0)
    steps = steps if steps >= 1 else 1
    h = (t1 - t0) / steps
    y = list(y0)
    for k in range(steps):
        t = t0 + h * k
        k1 = f(t, y)
        k2 = f(t + 0.5 * h, [y[i] + 0.5 * h * k1[i] for i in range(n)])
        k3 = f(t + 0.5 * h, [y[i] + 0.5 * h * k2[i] for i in range(n)])
        k4 = f(t + h, [y[i] + h * k3[i] for i in range(n)])
        for i in range(n):
            y[i] += h / 6.0 * (k1[i] + 2.0 * k2[i] + 2.0 * k3[i] + k4[i])
        if not all(math.isfinite(v) for v in y):
            raise OdeFailure("NonFinite")
    return y


# ----------------------------------------------------------------------------------------------- system
class Fail(Exception):
    def __init__(self, kind):
        super().__init__(kind)
        self.kind = kind  # Diverged | HighIndex | NonFinite


def jacobian_is_regular(f, x):
    jac = fd_jacobian(f, x, f(x))
    try:
        lu = Lu(jac, len(x))
    except SolveFailure:
        return False
    return lu.cond1(jac) <= P["max_cond_threshold"]


def signed_margin(v, lo, hi):
    w = hi - lo if hi > lo else 1.0
    a, b = v - lo, hi - v
    return (a if a <= b else b) / w


class System:
    def __init__(self, spec, defs):
        self.spec = spec
        self.comps = {d["id"]: d for d in defs}
        for d in defs:
            d["index"] = {n: i for i, n in enumerate(d["vars"])}

    def source_value(self, w, x, vars_):
        c = w["src_c"]
        if c == "$DESIGN_VAR":
            raw = x.get(w["src_p"], NAN)
        elif c == "$GLOBAL_CONST":
            raw = self.spec["constants"].get(w["src_p"], NAN)
        else:
            raw = vars_[c][self.comps[c]["index"][w["src_p"]]]
        return w.get("scale", 1.0) * raw + w.get("offset", 0.0)

    def bind_inputs(self, cid, x, vars_, skip_torn):
        for w in self.spec["wires"]:
            if w["dst_c"] == cid and not (skip_torn and w.get("torn")):
                vars_[cid][self.comps[cid]["index"][w["dst_p"]]] = self.source_value(w, x, vars_)

    def eval_component(self, cid, vars_, dae_stage):
        d = self.comps[cid]
        v = vars_[cid]
        if d["kind"] == "Algebraic":
            d["assign"](v)
        elif d["kind"] == "Implicit":
            unknowns = d["unknowns"]
            base = list(v)

            def f(u):
                w = list(base)
                for k, (_n, var, _lo, _hi) in enumerate(unknowns):
                    w[var] = u[k]
                r = [0.0] * len(unknowns)
                d["residual"](w, r)
                return r

            try:
                sol = solve(f, [0.5 * (lo + hi) for (_n, _v, lo, hi) in unknowns])
            except SolveFailure as e:
                raise Fail("NonFinite" if e.kind == "NonFinite" else "Diverged") from None
            for k, (_n, var, _lo, _hi) in enumerate(unknowns):
                v[var] = sol[k]
            d["assign"](v)
        else:
            if not dae_stage:
                states = d["states"]
                base = list(v)

                def rhs(t, y):
                    w = list(base)
                    for k, (_n, var, _x0) in enumerate(states):
                        w[var] = y[k]
                    if d["time_var"] is not None:
                        w[d["time_var"]] = t
                    r = [0.0] * len(states)
                    d["rates"](w, r)
                    return r

                try:
                    y = rk4(rhs, d["t_start"], d["t_end"], [s[2] for s in states], d["steps"])
                except OdeFailure:
                    raise Fail("NonFinite") from None
                for k, (_n, var, _x0) in enumerate(states):
                    v[var] = y[k]
                if d["time_var"] is not None:
                    v[d["time_var"]] = d["t_end"]
            d["assign"](v)

    def tear_pass(self, ids, torn, y, x, vars_, dae_stage):
        for k, w in enumerate(torn):
            vars_[w["dst_c"]][self.comps[w["dst_c"]]["index"][w["dst_p"]]] = y[k]
        for cid in ids:
            self.bind_inputs(cid, x, vars_, True)
            self.eval_component(cid, vars_, dae_stage)
        return [self.source_value(w, x, vars_) for w in torn]

    def close_block(self, ids, x, vars_, dae_stage, singular_is_high_index):
        torn = [w for w in self.spec["wires"] if w.get("torn") and w["dst_c"] in ids]
        if not torn:
            for cid in ids:
                self.bind_inputs(cid, x, vars_, False)
                self.eval_component(cid, vars_, dae_stage)
            return
        y0 = []
        for w in torn:
            dec = next((i for i in self.comps[w["dst_c"]]["inputs"] if i[0] == w["dst_p"]), None)
            if dec is not None and math.isfinite(dec[2]) and math.isfinite(dec[3]):
                y0.append(0.5 * (dec[2] + dec[3]))
            else:
                y0.append(1.0)
        scratch = {k: list(v) for k, v in vars_.items()}
        inner = []

        def f(y):
            try:
                g = self.tear_pass(ids, torn, y, x, scratch, dae_stage)
                return [a - b for a, b in zip(g, y)]
            except Fail as e:
                inner.append(e.kind)
                return [NAN] * len(y)

        try:
            sol = solve(f, y0)
        except SolveFailure as e:
            if e.kind == "Singular" and singular_is_high_index:
                raise Fail("HighIndex") from None
            raise Fail(inner[0] if inner else "Diverged") from None
        if singular_is_high_index and not jacobian_is_regular(f, sol):
            raise Fail("HighIndex")  # index-1 requires a regular algebraic Jacobian at the solution
        self.tear_pass(ids, torn, sol, x, vars_, dae_stage)

    def coupled_dae(self, ids, x, vars_):
        odes = [self.comps[i] for i in ids if self.comps[i]["kind"] == "Ode"]
        t0, t1, steps = odes[0]["t_start"], odes[0]["t_end"], odes[0]["steps"]
        if any((d["t_start"], d["t_end"], d["steps"]) != (t0, t1, steps) for d in odes):
            raise Fail("HighIndex")
        y0 = [s[2] for d in odes for s in d["states"]]
        stage = {k: list(v) for k, v in vars_.items()}
        failed = []

        def set_states(vs, t, y):
            k = 0
            for d in odes:
                for (_n, var, _x0) in d["states"]:
                    vs[d["id"]][var] = y[k]
                    k += 1
                if d["time_var"] is not None:
                    vs[d["id"]][d["time_var"]] = t

        def rhs(t, y):
            set_states(stage, t, y)
            try:
                self.close_block(ids, x, stage, True, True)
            except Fail as e:
                failed.append(e.kind)
                raise OdeFailure("AlgebraicClosure") from None
            out = []
            for d in odes:
                r = [0.0] * len(d["states"])
                d["rates"](stage[d["id"]], r)
                out.extend(r)
            return out

        try:
            y = rk4(rhs, t0, t1, y0, steps)
        except OdeFailure:
            raise Fail(failed[0] if failed else "NonFinite") from None
        set_states(vars_, t1, y)
        self.close_block(ids, x, vars_, True, True)

    def evaluate(self, design):
        x = {d["name"]: float(v) for d, v in zip(self.spec["design_vars"], design)}
        vars_ = {}
        for cid in sorted(self.comps):
            d = self.comps[cid]
            v = [NAN] * len(d["vars"])
            for (_n, var, _lo, _hi, default) in d["inputs"]:
                if math.isfinite(default):
                    v[var] = default
            vars_[cid] = v
        failure = None
        try:
            for b in self.spec["blocks"]:
                ids, strategy = b["ids"], b["strategy"]
                if strategy == "SEQUENTIAL_EVAL":
                    for cid in ids:
                        self.bind_inputs(cid, x, vars_, False)
                        self.eval_component(cid, vars_, False)
                elif strategy == "COUPLED_ODE_DAE":
                    self.coupled_dae(ids, x, vars_)
                else:
                    only = len(ids) == 1 and not any(w.get("torn") and w["dst_c"] == ids[0] for w in self.spec["wires"])
                    if only:
                        self.bind_inputs(ids[0], x, vars_, False)
                        self.eval_component(ids[0], vars_, False)
                    else:
                        self.close_block(ids, x, vars_, False, False)
        except Fail as e:
            failure = e.kind
        return self.collect(x, vars_, failure)

    def collect(self, x, vars_, failure):
        ports, violations = {}, []
        min_margin = INF
        nonfinite = False
        for cid in sorted(self.comps):
            d, v = self.comps[cid], vars_[cid]
            for k, name in enumerate(d["vars"]):
                if k == d["time_var"]:
                    continue
                ports[f"{cid}.{name}"] = v[k]
                if not math.isfinite(v[k]):
                    nonfinite = True
            bounded = [(i[0], i[1], i[2], i[3]) for i in d["inputs"]] + list(d["unknowns"])
            for (name, var, lo, hi) in bounded:
                if not (math.isfinite(lo) and math.isfinite(hi)):
                    continue
                m = signed_margin(v[var], lo, hi)
                if m != m:
                    continue
                min_margin = m if m < min_margin else min_margin
                if m < 0.0:
                    violations.append({"component_id": cid, "port_name": name, "observed": v[var],
                                       "certified_lo": lo, "certified_hi": hi, "signed_margin": m})
        def _get(c, p):
            return x.get(p, NAN) if c == "$DESIGN_VAR" else ports.get(f"{c}.{p}", NAN)
        objectives = {o["id"]: _get(o["src_c"], o["src_p"]) for o in self.spec["objectives"]}
        constraints, slacks, thresholds = {}, {}, {}
        for c in self.spec["constraints"]:
            val = _get(c["src_c"], c["src_p"])
            constraints[c["id"]] = val
            # symbolic right-hand side (SystemConstraintSpec v2): the synthetic kernel's port replaces the scalar
            rhs = _get(c["rhs_c"], c["rhs_p"]) if c.get("rhs_c") else c["threshold"]
            thresholds[c["id"]] = rhs
            # uniform slack: lhs - rhs >= 0 for >=, > ; rhs - lhs >= 0 for <=, <
            slacks[c["id"]] = rhs - val if c["comparator"].startswith("<") else val - rhs
        if any(not math.isfinite(v) for v in list(objectives.values()) + list(constraints.values())
               + list(thresholds.values())):
            nonfinite = True
        status = {"Diverged": "SccSolverDiverged", "HighIndex": "UnsupportedHighIndexDae",
                  "NonFinite": "NonFiniteNumeric"}.get(failure) if failure else (
            "NonFiniteNumeric" if nonfinite else "UnverifiedExtrapolation" if violations else "CertifiedInDomain")
        out = {"status": status, "design": x, "objectives": objectives, "constraints": constraints, "slacks": slacks,
               "thresholds": thresholds, "ports": ports, "violations": violations,
               "min_margin": min_margin if math.isfinite(min_margin) else 1.0}
        bounds = [d["name"] for d in self.spec["design_vars"]
                  if x.get(d["name"], NAN) < d["lo"] or x.get(d["name"], NAN) > d["hi"]]
        if bounds:
            out["out_of_bounds"] = bounds
        return out


def _jsonable(obj):
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    return obj


def main(spec, defs):
    sysm = System(spec, defs)
    try:
        req = json.loads(sys.stdin.read())
    except ValueError as exc:
        sys.stderr.write(f"artifax-oracle: invalid request JSON: {exc}\n")
        return 2
    cmd = req.get("cmd")
    names = [d["name"] for d in spec["design_vars"]]

    def vec(p):
        return [float(p[n]) for n in names] if isinstance(p, dict) else [float(v) for v in p]

    if cmd == "info":
        out = {"protocol": "artifax.sim.v1", "model_digest": spec["model_digest"], "components": sorted(sysm.comps)}
    elif cmd == "probe":
        out = {"results": [sysm.evaluate(vec(p)) for p in req.get("points") or ()]}
    else:
        sys.stderr.write(f"artifax-oracle: unsupported cmd {cmd!r} (the oracle answers info and probe)\n")
        return 2
    sys.stdout.write(json.dumps(_jsonable(out), allow_nan=False) + "\n")
    return 0
