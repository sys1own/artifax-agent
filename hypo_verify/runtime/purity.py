"""Purity instrumentation helpers for sealed research kernels.

Extracted (read-only helpers only) from the retired autonomic-healing package:

* :func:`instrument_purity` rewrites a kernel so that every projection / stabilizer write to the
  state buffer is routed through a runtime-owned counter (``buf.diag``).
* :func:`purity_audit_from_diag` turns the runtime counters into a ``PurityAudit`` that exposes
  ``total_steps``, ``preserved_steps``, ``projected_steps``, ``stabilized_steps`` and
  ``enforcement_ratio = (projected + stabilized) / max(1, total)``.
* :func:`_intrinsic_defs` supplies scalar intrinsic helper definitions that kernels may call.

No kernel is ever mutated beyond adding observation counters; nothing here heals or repairs code.
"""
from __future__ import annotations

import ast
import copy
import math
from typing import Iterable, List, Optional

DIAG_TOTAL_STEPS = 0
DIAG_PRESERVED_STEPS = 1
DIAG_PROJECTED_STEPS = 2
DIAG_STABILIZED_STEPS = 3
DIAG_STAB_HITS = 4
DIAG_MAX_PROJ_DRIFT = 5
DIAG_STEP_PROJ_DRIFT = 6
DIAG_STEP_STAB_HITS = 7
DIAG_SIZE = 8

def _call_name(func: ast.expr) -> Optional[str]:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        return f"{func.value.id}.{func.attr}"
    return None


def instrument_purity(code: str) -> str:
    tree = ast.parse(code)
    marker = "_invar_purity_mark"
    tree.body = [node for node in tree.body if not isinstance(node, ast.FunctionDef) or node.name not in {marker, "_invar_purity_value"}]
    if any(isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "buf" and node.attr == "diag" for node in ast.walk(tree)):
        raise ValueError("purity diagnostics are runtime-owned")
    if not any(isinstance(n, ast.FunctionDef) and n.name == marker for n in tree.body):
        helper = '''
def _invar_purity_mark(buf, before, after, stabilizer):
    drift = abs(after-before)
    if not math.isfinite(before) or not math.isfinite(after):
        drift = 1e300
    if stabilizer and before != after:
        buf.diag[4] = buf.diag[4]+1.0
        buf.diag[7] = 1.0
    if not stabilizer:
        buf.diag[6] = max(buf.diag[6], drift)
'''
        tree.body[0:0] = ast.parse(helper).body
    for fn in tree.body:
        if not isinstance(fn, ast.FunctionDef) or fn.name.startswith("_invar_purity_"): continue
        if not fn.args.args or fn.args.args[0].arg != "buf": continue
        stabilizer = fn.name.startswith("_invar_stabilize")
        projection = fn.name.startswith(("_invar_project", "_invar_enforce"))
        class Instrument(ast.NodeTransformer):
            def visit_FunctionDef(self, node): return node
            def visit_AugAssign(self, node):
                old = copy.deepcopy(node.target); old.ctx = ast.Load()
                return self.visit_Assign(ast.copy_location(ast.Assign(targets=[node.target], value=ast.BinOp(left=old, op=node.op, right=node.value)), node))
            def visit_Assign(self, node):
                if len(node.targets) != 1: return node
                target = node.targets[0]
                if not isinstance(target, ast.Subscript) or ast.unparse(target.value) not in {"buf.data", "state"}: return node
                if isinstance(node.value, ast.Call) and _call_name(node.value.func) == "_invar_purity_value": return node
                if stabilizer or projection:
                    old = copy.deepcopy(target); old.ctx = ast.Load()
                    value = ast.Call(func=ast.Name(id="_invar_purity_value", ctx=ast.Load()),
                        args=[ast.Name(id="buf", ctx=ast.Load()), old, node.value, ast.Constant(float(stabilizer))], keywords=[])
                    return ast.copy_location(ast.Assign(targets=node.targets, value=value), node)
                target_src = ast.unparse(target)
                clamps = [c for c in ast.walk(node.value) if isinstance(c, ast.Call) and _call_name(c.func) in {"min", "max", "clamp", "clip"}]
                if not clamps: return node
                if any(target_src in ast.unparse(c) for c in clamps):
                    old = copy.deepcopy(target); old.ctx = ast.Load()
                    value = ast.Call(func=ast.Name(id="_invar_purity_value", ctx=ast.Load()),
                        args=[ast.Name(id="buf", ctx=ast.Load()), old, node.value, ast.Constant(0.0)], keywords=[])
                    return ast.copy_location(ast.Assign(targets=node.targets, value=value), node)
                # Guarded domain clamp inside a derived expression (e.g. math.log(max(x, 1e-300))):
                # instrument the clamp itself against its non-constant argument rather than the
                # previous step's slot value.
                class _InstrumentClamp(ast.NodeTransformer):
                    def visit_Call(self, cnode):
                        if _call_name(cnode.func) == "_invar_purity_value":
                            return cnode
                        self.generic_visit(cnode)
                        if _call_name(cnode.func) in {"min", "max", "clamp", "clip"} and len(cnode.args) >= 2:
                            non_const = [a for a in cnode.args if not isinstance(a, ast.Constant)]
                            if len(non_const) == 1:
                                raw_arg = copy.deepcopy(non_const[0])
                                return ast.copy_location(
                                    ast.Call(func=ast.Name(id="_invar_purity_value", ctx=ast.Load()),
                                        args=[ast.Name(id="buf", ctx=ast.Load()), raw_arg, cnode, ast.Constant(0.0)], keywords=[]),
                                    cnode,
                                )
                        return cnode
                new_val = _InstrumentClamp().visit(copy.deepcopy(node.value))
                return ast.copy_location(ast.Assign(targets=node.targets, value=new_val), node)
        transform = Instrument()
        fn.body = [transform.visit(statement) for statement in fn.body]
    if not any(isinstance(n, ast.FunctionDef) and n.name == "_invar_purity_value" for n in tree.body):
        tree.body[0:0] = ast.parse('''
def _invar_purity_value(buf, before, after, stabilizer):
    _invar_purity_mark(buf, before, after, stabilizer)
    return after
''').body
    if not any(isinstance(n, ast.Import) and any(a.name == "math" and a.asname in {None, "math"} for a in n.names) for n in tree.body):
        tree.body.insert(0, ast.Import(names=[ast.alias(name="math")]))
    helpers = [next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name) for name in (marker, "_invar_purity_value")]
    tree.body = [n for n in tree.body if n not in helpers]
    position = next((i for i,n in enumerate(tree.body) if isinstance(n, ast.FunctionDef)), len(tree.body))
    tree.body[position:position] = helpers
    return ast.unparse(ast.fix_missing_locations(tree))


def purity_audit_from_diag(diag, *, domain_tag, static_purity_passed, violations=()):
    from ..research.meaningfulness import PurityAudit
    if len(diag) != DIAG_SIZE or any(not math.isfinite(v) or v < 0 for v in diag):
        raise ValueError("invalid per-step purity diagnostics")
    counts = [int(v) for v in diag[:5]]
    if any(a != b for a, b in zip(counts, diag[:5])): raise ValueError("purity counters must be integral")
    total, preserved, projected, stabilized, hits = counts
    return PurityAudit(static_purity_passed=static_purity_passed, violations=tuple(violations),
        runtime_stabilizer_hits=hits, runtime_max_proj_residual=diag[DIAG_MAX_PROJ_DRIFT],
        total_steps=total, preserved_steps=preserved, projected_steps=projected, stabilized_steps=stabilized,
        enforcement_ratio=(projected+stabilized)/max(1,total), domain_tag=domain_tag)


_SAFE_DIV_HELPER = "_invar_sdiv"
_SAFE_DIV_SRC = (
    "def _invar_sdiv(a, b):\n"
    "    if not math.isfinite(a):\n"
    "        a = math.copysign(1e100, a) if math.isinf(a) else 0.0\n"
    "    if not math.isfinite(b):\n"
    "        return 0.0\n"
    "    if b >= 0.0 and b < 1e-30:\n"
    "        return a / 1e-30\n"
    "    if b < 0.0 and b > -1e-30:\n"
    "        return a / (-1e-30)\n"
    "    return a / b\n"
)


def _intrinsic_defs(used: Iterable[str]) -> List[ast.FunctionDef]:
    """AST helper definitions for scalar intrinsics missing from builtins."""
    src = {
        "clamp": "def clamp(x, lo, hi):\n    return max(lo, min(hi, x))\n",
        "clip": "def clip(x, lo, hi):\n    return clamp(x, lo, hi)\n",
        "sign": "def sign(x):\n    return 1.0 if x > 0.0 else (-1.0 if x < 0.0 else 0.0)\n",
        "sgn": "def sgn(x):\n    return sign(x)\n",
        "sq": "def sq(x):\n    return x * x\n",
        "lerp": "def lerp(a, b, t):\n    return a + t * (b - a)\n",
        "safe_div": "def safe_div(a, b):\n    return a / (b if abs(b) > 1e-30 else 1e-30)\n",
        "invar_splitmix64_stateless": (
            "def invar_splitmix64_stateless(seed, step, channel):\n"
            "    m = 18446744073709551615\n"
            "    s = int(seed) & m\n"
            "    st = int(step) & m\n"
            "    ch = int(channel) & m\n"
            "    z = (s + ((st * 11400714819323198485) & m) + ((ch * 13787848793156543929) & m)) & m\n"
            "    z = ((z ^ (z >> 30)) * 13787848793156543929) & m\n"
            "    z = ((z ^ (z >> 27)) * 10723151780598845931) & m\n"
            "    return (z ^ (z >> 31)) & m\n"
        ),
        "invar_rand_u01": (
            "def invar_rand_u01(seed, step, channel):\n"
            "    val = invar_splitmix64_stateless(seed, step, channel)\n"
            "    u = (val >> 11) * (1.0 / 9007199254740992.0)\n"
            "    return 1e-15 if u <= 1e-15 else (1.0 - 1e-15 if u >= 1.0 - 1e-15 else u)\n"
        ),
        "prng_uniform": (
            "def prng_uniform(seed, k):\n"
            "    m = 18446744073709551615\n"
            "    z = (((int(seed) & m) * 11400714819323198485) & m) + (int(k) & m) + 11400714819323198485\n"
            "    z = z & m\n"
            "    z = ((z ^ (z >> 30)) * 13787848793156543929) & m\n"
            "    z = ((z ^ (z >> 27)) * 10723151780598845931) & m\n"
            "    z = z ^ (z >> 31)\n"
            "    return (z >> 11) * (1.0 / 9007199254740992.0)\n"
        ),
        "invar_rand_normal": (
            "def invar_rand_normal(seed, step, channel):\n"
            "    ch = int(channel) & 18446744073709551615\n"
            "    u1 = invar_rand_u01(seed, step, ch * 2)\n"
            "    u2 = invar_rand_u01(seed, step, ch * 2 + 1)\n"
            "    return math.sqrt(-2.0 * math.log(u1)) * math.cos(6.2831853071795864769 * u2)\n"
        ),
        "invar_rand_poisson": (
            "def invar_rand_poisson(seed, step, lam):\n"
            "    if lam <= 0.0:\n"
            "        return 0.0\n"
            "    if lam < 30.0:\n"
            "        L = math.exp(-lam)\n"
            "        k = 0\n"
            "        p = 1.0\n"
            "        while p > L and k < 256:\n"
            "            k = k + 1\n"
            "            p = p * invar_rand_u01(seed, step, 1000 + k)\n"
            "        return float(k - 1)\n"
            "    z = invar_rand_normal(seed, step, 999)\n"
            "    res = math.floor(lam + math.sqrt(lam) * z + 0.5)\n"
            "    return 0.0 if res < 0.0 else res\n"
        ),
        "invar_rand_binomial": (
            "def invar_rand_binomial(seed, step, n, p):\n"
            "    if n <= 0.0 or p <= 0.0:\n"
            "        return 0.0\n"
            "    if p >= 1.0:\n"
            "        return math.floor(n)\n"
            "    if n < 64.0:\n"
            "        hits = 0\n"
            "        for i in range(int(n)):\n"
            "            if invar_rand_u01(seed, step, 2000 + i) < p:\n"
            "                hits = hits + 1\n"
            "        return float(hits)\n"
            "    mu = n * p\n"
            "    sigma = math.sqrt(n * p * (1.0 - p))\n"
            "    z = invar_rand_normal(seed, step, 1999)\n"
            "    val = math.floor(mu + sigma * z + 0.5)\n"
            "    nf = math.floor(n)\n"
            "    return 0.0 if val < 0.0 else (nf if val > nf else val)\n"
        ),
        "welford_mean_update": (
            "def welford_mean_update(mean, x, k):\n"
            "    return mean + (x - mean) / (1.0 if k < 1.0 else k)\n"
        ),
        "welford_m2_update": (
            "def welford_m2_update(m2, mean_old, mean_new, x):\n"
            "    return m2 + (x - mean_old) * (x - mean_new)\n"
        ),
        "welford_cov_update": (
            "def welford_cov_update(c_xy, mean_x_old, x, mean_y_new, y):\n"
            "    return c_xy + (x - mean_x_old) * (y - mean_y_new)\n"
        ),
        "norm_cdf": (
            "def norm_cdf(x):\n"
            "    return 0.5 * (1.0 + math.erf(x * 0.70710678118654752440))\n"
        ),
        "norm_ppf": (
            "def norm_ppf(p):\n"
            "    pc = 1e-15 if p <= 1e-15 else (1.0 - 1e-15 if p >= 1.0 - 1e-15 else p)\n"
            "    if pc < 0.02425:\n"
            "        q = math.sqrt(-2.0 * math.log(pc))\n"
            "        return (((((-7.784894002430293e-03 * q - 3.223964580411365e-01) * q - 2.400758277161838e+00) * q - 2.549732539343734e+00) * q + 4.374664141464968e+00) * q + 2.938163982698783e+00) / ((((7.784695709041462e-03 * q + 3.224671290700398e-01) * q + 2.445134137142996e+00) * q + 3.754408661907416e+00) * q + 1.0)\n"
            "    if pc <= 0.97575:\n"
            "        q = pc - 0.5\n"
            "        r = q * q\n"
            "        return (((((-3.969683028665376e+01 * r + 2.209460984245205e+02) * r - 2.759285104469687e+02) * r + 1.383577518672690e+02) * r - 3.066479806614716e+01) * r + 2.506628277459239e+00) * q / (((((-5.447609879822406e+01 * r + 1.615858368580409e+02) * r - 1.556989798598866e+02) * r + 6.680131188771972e+01) * r - 1.328068155288572e+01) * r + 1.0)\n"
            "    q = math.sqrt(-2.0 * math.log(1.0 - pc))\n"
            "    return -(((((-7.784894002430293e-03 * q - 3.223964580411365e-01) * q - 2.400758277161838e+00) * q - 2.549732539343734e+00) * q + 4.374664141464968e+00) * q + 2.938163982698783e+00) / ((((7.784695709041462e-03 * q + 3.224671290700398e-01) * q + 2.445134137142996e+00) * q + 3.754408661907416e+00) * q + 1.0)\n"
        ),
        "logistic_sigmoid": (
            "def logistic_sigmoid(x):\n"
            "    xc = 80.0 if x > 80.0 else (-80.0 if x < -80.0 else x)\n"
            "    return 1.0 / (1.0 + math.exp(-xc))\n"
        ),
        "logit": (
            "def logit(p):\n"
            "    pc = 1e-15 if p < 1e-15 else (1.0 - 1e-15 if p > 1.0 - 1e-15 else p)\n"
            "    return math.log(pc / (1.0 - pc))\n"
        ),
        "hill_eq": (
            "def hill_eq(c, ec50, n):\n"
            "    if c <= 0.0:\n"
            "        return 0.0\n"
            "    cn = (c if c > 0.0 else 0.0) ** n\n"
            "    kn = (ec50 if ec50 > 1e-15 else 1e-15) ** n\n"
            "    return cn / (cn + kn + 1e-30)\n"
        ),
        "michaelis_menten": (
            "def michaelis_menten(s, vmax, km):\n"
            "    sc = s if s > 0.0 else 0.0\n"
            "    return (vmax * sc) / ((km if km > 1e-15 else 1e-15) + sc)\n"
        ),
        "kl_term": (
            "def kl_term(p, q):\n"
            "    qc = q if q > 1e-30 else 1e-30\n"
            "    if p <= 0.0:\n"
            "        return qc\n"
            "    val = p * math.log(p / qc) - p + qc\n"
            "    return val if val > 0.0 else 0.0\n"
        ),
        "shannon_term": (
            "def shannon_term(p):\n"
            "    if p <= 0.0:\n"
            "        return 0.0\n"
            "    return -p * math.log(p)\n"
        ),
        "gammainc_reg": (
            "def gammainc_reg(a, x):\n"
            "    ac = a if a > 1e-12 else 1e-12\n"
            "    if x <= 0.0:\n"
            "        return 0.0\n"
            "    ratio = (x / ac) ** (1.0 / 3.0)\n"
            "    mu = 1.0 - 1.0 / (9.0 * ac)\n"
            "    sigma = math.sqrt(1.0 / (9.0 * ac))\n"
            "    return norm_cdf((ratio - mu) / (sigma if sigma > 1e-15 else 1e-15))\n"
        ),
        "betainc_reg": (
            "def betainc_reg(a, b, x):\n"
            "    if x <= 0.0:\n"
            "        return 0.0\n"
            "    if x >= 1.0:\n"
            "        return 1.0\n"
            "    ac = a if a > 1e-12 else 1e-12\n"
            "    bc = b if b > 1e-12 else 1e-12\n"
            "    mean = ac / (ac + bc)\n"
            "    var = (ac * bc) / ((ac + bc) * (ac + bc) * (ac + bc + 1.0))\n"
            "    sigma = math.sqrt(var)\n"
            "    return norm_cdf((x - mean) / (sigma if sigma > 1e-15 else 1e-15))\n"
        ),
    }
    needed = set(used) & set(src)
    # Transitive dependencies for PRNG and special functions
    if needed & {"invar_rand_poisson", "invar_rand_binomial"}:
        needed.add("invar_rand_normal")
        needed.add("invar_rand_u01")
    if "invar_rand_normal" in needed:
        needed.add("invar_rand_u01")
    if "invar_rand_u01" in needed:
        needed.add("invar_splitmix64_stateless")
    if needed & {"gammainc_reg", "betainc_reg"}:
        needed.add("norm_cdf")
    if "clip" in needed:
        needed.add("clamp")
    if "sgn" in needed:
        needed.add("sign")
    order = [
        "clamp", "clip", "sign", "sgn", "sq", "lerp", "safe_div",
        "invar_splitmix64_stateless", "invar_rand_u01", "prng_uniform", "invar_rand_normal",
        "invar_rand_poisson", "invar_rand_binomial",
        "welford_mean_update", "welford_m2_update", "welford_cov_update",
        "norm_cdf", "norm_ppf", "logistic_sigmoid", "logit", "hill_eq",
        "michaelis_menten", "kl_term", "shannon_term", "gammainc_reg", "betainc_reg",
    ]
    out: List[ast.FunctionDef] = []
    for name in order:
        if name in needed:
            out.extend(ast.parse(src[name]).body)
    return out


def inject_intrinsics(code: str) -> str:
    """Prepend the canonical definitions of scalar intrinsics a kernel calls but does not define.

    Deterministic and idempotent: only names that are used and not defined at module level are added, and a
    kernel-supplied redefinition of an intrinsic is left untouched so downstream gates can reject it.
    """
    tree = ast.parse(code)
    defined = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
    used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)} - defined
    helpers = [d for d in _intrinsic_defs(used) if d.name not in defined]
    if not helpers:
        return code
    prefix_len = 0
    for index, node in enumerate(tree.body):
        is_doc = index == 0 and isinstance(node, ast.Expr) and isinstance(getattr(node, "value", None), ast.Constant) and isinstance(node.value.value, str)
        if is_doc or isinstance(node, (ast.Import, ast.ImportFrom)):
            prefix_len = index + 1
        else:
            break
    tree.body[prefix_len:prefix_len] = helpers
    if not any(isinstance(n, ast.Import) and any(a.name == "math" and a.asname in {None, "math"} for a in n.names) for n in tree.body):
        tree.body.insert(0, ast.Import(names=[ast.alias(name="math")]))
    return ast.unparse(ast.fix_missing_locations(tree)) + "\n"
