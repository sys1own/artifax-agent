"""Isolated Python kernel runner (replaces the retired C++20 bridge).

Every kernel executes in a short-lived child interpreter; candidate code is NEVER executed in the
server process.  :meth:`IsolatedKernelRunner.run_python` unconditionally applies, in order:

1. ``validate_kernel_ast_allowlist`` (strict AST allow-list, fail-closed),
2. OS resource limits (POSIX ``rlimit`` values in ``preexec_fn``; a Win32 Job Object with
   ``ActiveProcessLimit=1``, memory and CPU caps on Windows),
3. ``sys.addaudithook`` inside the child, denying file writes, process creation, network, ctypes
   and any import other than ``math`` / ``json`` / ``time`` while still permitting the stdout pipe,
4. ``_sanitized_child_env()`` (no ``*_API_KEY`` / ``*_TOKEN`` leakage) and ``python -I``.

The child prelude (scalar math, SplitMix64 / Welford intrinsics) mirrors ``research.purity`` so the
purity counters in ``buf.diag`` are runtime-owned.
"""
from __future__ import annotations

import ast
import ctypes
import hashlib
import json
import math
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from .isolation import (
    IsolationViolation,
    _WindowsJobObject,
    _direct_python_executable,
    _sanitized_child_env,
    validate_kernel_ast_allowlist,
)

try:
    import resource
except ImportError:  # Windows has no POSIX resource module
    resource = None


class SimulationBuffer(ctypes.Structure):
    """C layout of the simulation buffer (kept for layout-compatibility checks)."""

    _fields_ = [
        ("size", ctypes.c_size_t),
        ("dt", ctypes.c_double),
        ("steps", ctypes.c_uint32),
        ("data", ctypes.POINTER(ctypes.c_double)),
        ("diag", ctypes.POINTER(ctypes.c_double)),
    ]


class KernelExecutionError(RuntimeError):
    """Raised when a kernel fails, diverges, times out or exceeds memory."""

    def __init__(self, message: str, *, timed_out: bool = False,
                 returncode: Optional[int] = None, compile_error: bool = False):
        super().__init__(message)
        self.timed_out = timed_out
        self.returncode = returncode
        # Retained for API compatibility with callers that branch on it; always False here because
        # there is no compiler stage.
        self.compile_error = compile_error


CUSTOM_DISCRETE_MAP = "custom_discrete_map"
RK4_ODE = "rk4_ode"
ARCHETYPE_DYNAMICAL_STEPPER = "archetype_dynamical_stepper"
ARCHETYPE_MONTE_CARLO_ENSEMBLE = "archetype_monte_carlo_ensemble"
ARCHETYPE_EQUILIBRIUM_FIXED_POINT = "archetype_equilibrium_fixed_point"
ARCHETYPE_PARAMETER_BIFURCATION_SWEEP = "archetype_parameter_bifurcation_sweep"
EXECUTION_ARCHETYPES = (
    ARCHETYPE_DYNAMICAL_STEPPER,
    ARCHETYPE_MONTE_CARLO_ENSEMBLE,
    ARCHETYPE_EQUILIBRIUM_FIXED_POINT,
    ARCHETYPE_PARAMETER_BIFURCATION_SWEEP,
)
KERNEL_MODES = (RK4_ODE, CUSTOM_DISCRETE_MAP) + EXECUTION_ARCHETYPES

# Bare names the child prelude injects into the kernel namespace.  They are pure scalar helpers
# owned by the runner, so the AST allow-list treats them as resolved names.
RUNNER_INTRINSIC_NAMES = frozenset({
    "clamp", "clip", "sign", "sgn", "sq", "lerp", "safe_div",
    "invar_splitmix64_stateless", "invar_rand_u01", "invar_rand_normal", "invar_rand_poisson",
    "invar_rand_binomial", "welford_mean_update", "welford_m2_update", "welford_cov_update",
    "norm_cdf", "norm_ppf", "logistic_sigmoid", "logit", "hill_eq", "michaelis_menten",
    "kl_term", "shannon_term", "gammainc_reg", "betainc_reg",
    "sqrt", "sin", "cos", "tan", "asin", "acos", "atan", "atan2", "sinh", "cosh", "tanh", "erf", "erfc",
    "exp", "log", "log2", "log10", "floor", "ceil", "fabs", "isfinite", "isnan", "isinf", "pi", "e", "e_euler",
})

_PURITY_HELPER_NAMES = frozenset({"_invar_purity_mark", "_invar_purity_value"})
_CANONICAL_PURITY_HELPERS = (
    """
def _invar_purity_mark(buf, before, after, stabilizer):
    drift = abs(after-before)
    if not math.isfinite(before) or not math.isfinite(after):
        drift = 1e300
    if stabilizer and before != after:
        buf.diag[4] = buf.diag[4]+1.0
        buf.diag[7] = 1.0
    if not stabilizer:
        buf.diag[6] = max(buf.diag[6], drift)
""",
    """
def _invar_purity_value(buf, before, after, stabilizer):
    _invar_purity_mark(buf, before, after, stabilizer)
    return after
""",
)


def _canonical_purity_dumps() -> Dict[str, str]:
    return {
        node.name: ast.dump(node, include_attributes=False)
        for src in _CANONICAL_PURITY_HELPERS
        for node in ast.parse(src).body
        if isinstance(node, ast.FunctionDef)
    }


def _strip_runtime_owned_helpers(code: str) -> str:
    """Remove the two runtime-owned purity helpers iff they match the canonical definitions.

    ``buf.diag`` is runtime-owned: the allow-list rejects it everywhere except inside these exact
    helpers.  A same-named function with any other body is left in place and is therefore rejected.
    """
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return code
    canonical = _canonical_purity_dumps()
    kept = [
        n for n in tree.body
        if not (isinstance(n, ast.FunctionDef) and n.name in canonical
                and ast.dump(n, include_attributes=False) == canonical[n.name])
    ]
    if len(kept) == len(tree.body):
        return code
    tree.body = kept
    return ast.unparse(tree)


def kernel_allowlist_violations(code: str, *, entry_function: str = "simulation_step") -> List[str]:
    """Allow-list violations for ``code`` after stripping the canonical runtime-owned helpers."""
    stripped = _strip_runtime_owned_helpers(code)
    return validate_kernel_ast_allowlist(
        stripped,
        require_simulation_step=(entry_function == "simulation_step"),
        extra_allowed_names=set(RUNNER_INTRINSIC_NAMES) | set(_PURITY_HELPER_NAMES),
    )



_PY_RUNNER_SOURCE = r'''
import json, math, sys, time, traceback, linecache  # noqa: F401  (pre-imported before the audit hook)

# ---- resource limits (POSIX; Windows is enforced by the parent Job Object) --------------------
def _apply_posix_rlimits(cpu_s, as_bytes):
    try:
        import resource
    except ImportError:
        return
    for name, value in (("RLIMIT_CPU", (cpu_s, cpu_s + 5)), ("RLIMIT_FSIZE", (0, 0)),
                        ("RLIMIT_NOFILE", (32, 32)), ("RLIMIT_AS", (as_bytes, as_bytes)),
                        ("RLIMIT_NPROC", (0, 0))):
        try:
            resource.setrlimit(getattr(resource, name), value)
        except (ValueError, OSError, AttributeError):
            pass

# ---- scalar intrinsics (runtime-owned) ---------------------------------------------------------
def clamp(x, lo, hi):
    return min(max(x, lo), hi)


def clip(x, lo, hi):
    return clamp(x, lo, hi)


def sign(x):
    return 1.0 if x > 0.0 else (-1.0 if x < 0.0 else 0.0)


def sgn(x):
    return sign(x)


def sq(x):
    return x * x


def lerp(a, b, t):
    return a + t * (b - a)


def safe_div(a, b):
    return a / (b if abs(b) > 1e-30 else 1e-30)


_MASK64 = (1 << 64) - 1


def invar_splitmix64_stateless(seed, step, channel):
    s = int(seed) & _MASK64
    st = int(step) & _MASK64
    ch = int(channel) & _MASK64
    z = (s + ((st * 0x9E3779B97F4A7C15) & _MASK64) + ((ch * 0xBF58476D1CE4E5B9) & _MASK64)) & _MASK64
    z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & _MASK64
    z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & _MASK64
    return (z ^ (z >> 31)) & _MASK64


def invar_rand_u01(seed, step, channel):
    val = invar_splitmix64_stateless(seed, step, channel)
    u = (val >> 11) * (1.0 / 9007199254740992.0)
    return 1e-15 if u <= 1e-15 else (1.0 - 1e-15 if u >= 1.0 - 1e-15 else u)


def invar_rand_normal(seed, step, channel):
    ch = int(channel) & _MASK64
    u1 = invar_rand_u01(seed, step, (ch * 2) & _MASK64)
    u2 = invar_rand_u01(seed, step, (ch * 2 + 1) & _MASK64)
    return math.sqrt(-2.0 * math.log(u1)) * math.cos(6.2831853071795864769 * u2)


def invar_rand_poisson(seed, step, lam):
    if lam <= 0.0:
        return 0.0
    if lam < 30.0:
        L = math.exp(-lam)
        k = 0
        p = 1.0
        while p > L and k < 256:
            k += 1
            p *= invar_rand_u01(seed, step, 1000 + k)
        return float(k - 1)
    z = invar_rand_normal(seed, step, 999)
    res = math.floor(lam + math.sqrt(lam) * z + 0.5)
    return 0.0 if res < 0.0 else res


def invar_rand_binomial(seed, step, n, p):
    if n <= 0.0 or p <= 0.0:
        return 0.0
    if p >= 1.0:
        return math.floor(n)
    if n < 64.0:
        hits = 0
        ni = int(n)
        for i in range(ni):
            if invar_rand_u01(seed, step, 2000 + i) < p:
                hits += 1
        return float(hits)
    mu = n * p
    sigma = math.sqrt(n * p * (1.0 - p))
    z = invar_rand_normal(seed, step, 1999)
    val = math.floor(mu + sigma * z + 0.5)
    n_floor = math.floor(n)
    return 0.0 if val < 0.0 else (n_floor if val > n_floor else val)


def welford_mean_update(mean, x, k):
    return mean + (x - mean) / (1.0 if k < 1.0 else k)


def welford_m2_update(m2, mean_old, mean_new, x):
    return m2 + (x - mean_old) * (x - mean_new)


def welford_cov_update(c_xy, mean_x_old, x, mean_y_new, y):
    return c_xy + (x - mean_x_old) * (y - mean_y_new)


def norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x * 0.70710678118654752440))


def norm_ppf(p):
    pc = 1e-15 if p <= 1e-15 else (1.0 - 1e-15 if p >= 1.0 - 1e-15 else p)
    a1, a2, a3, a4, a5, a6 = -3.969683028665376e+01, 2.209460984245205e+02, -2.759285104469687e+02, 1.383577518672690e+02, -3.066479806614716e+01, 2.506628277459239e+00
    b1, b2, b3, b4, b5 = -5.447609879822406e+01, 1.615858368580409e+02, -1.556989798598866e+02, 6.680131188771972e+01, -1.328068155288572e+01
    c1, c2, c3, c4, c5, c6 = -7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e+00, -2.549732539343734e+00, 4.374664141464968e+00, 2.938163982698783e+00
    d1, d2, d3, d4 = 7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e+00, 3.754408661907416e+00
    p_low = 0.02425
    p_high = 1.0 - p_low
    if pc < p_low:
        q = math.sqrt(-2.0 * math.log(pc))
        return (((((c1 * q + c2) * q + c3) * q + c4) * q + c5) * q + c6) / ((((d1 * q + d2) * q + d3) * q + d4) * q + 1.0)
    elif pc <= p_high:
        q = pc - 0.5
        r = q * q
        return (((((a1 * r + a2) * r + a3) * r + a4) * r + a5) * r + a6) * q / (((((b1 * r + b2) * r + b3) * r + b4) * r + b5) * r + 1.0)
    else:
        q = math.sqrt(-2.0 * math.log(1.0 - pc))
        return -(((((c1 * q + c2) * q + c3) * q + c4) * q + c5) * q + c6) / ((((d1 * q + d2) * q + d3) * q + d4) * q + 1.0)


def logistic_sigmoid(x):
    xc = 80.0 if x > 80.0 else (-80.0 if x < -80.0 else x)
    return 1.0 / (1.0 + math.exp(-xc))


def logit(p):
    pc = 1e-15 if p < 1e-15 else (1.0 - 1e-15 if p > 1.0 - 1e-15 else p)
    return math.log(pc / (1.0 - pc))


def hill_eq(c, ec50, n):
    if c <= 0.0:
        return 0.0
    cn = (c if c > 0.0 else 0.0) ** n
    kn = (ec50 if ec50 > 1e-15 else 1e-15) ** n
    return cn / (cn + kn + 1e-30)


def michaelis_menten(s, vmax, km):
    sc = s if s > 0.0 else 0.0
    return (vmax * sc) / ((km if km > 1e-15 else 1e-15) + sc)


def kl_term(p, q):
    qc = q if q > 1e-30 else 1e-30
    if p <= 0.0:
        return qc
    val = p * math.log(p / qc) - p + qc
    return val if val > 0.0 else 0.0


def shannon_term(p):
    if p <= 0.0:
        return 0.0
    return -p * math.log(p)


def gammainc_reg(a, x):
    ac = a if a > 1e-12 else 1e-12
    if x <= 0.0:
        return 0.0
    ratio = (x / ac) ** (1.0 / 3.0)
    mu = 1.0 - 1.0 / (9.0 * ac)
    sigma = math.sqrt(1.0 / (9.0 * ac))
    return norm_cdf((ratio - mu) / (sigma if sigma > 1e-15 else 1e-15))


def betainc_reg(a, b, x):
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    ac = a if a > 1e-12 else 1e-12
    bc = b if b > 1e-12 else 1e-12
    mean = ac / (ac + bc)
    var = (ac * bc) / ((ac + bc) * (ac + bc) * (ac + bc + 1.0))
    sigma = math.sqrt(var)
    return norm_cdf((x - mean) / (sigma if sigma > 1e-15 else 1e-15))


for _fn_name, _fn_obj in [
    ("invar_splitmix64_stateless", invar_splitmix64_stateless),
    ("invar_rand_u01", invar_rand_u01),
    ("invar_rand_normal", invar_rand_normal),
    ("invar_rand_poisson", invar_rand_poisson),
    ("invar_rand_binomial", invar_rand_binomial),
    ("welford_mean_update", welford_mean_update),
    ("welford_m2_update", welford_m2_update),
    ("welford_cov_update", welford_cov_update),
    ("norm_cdf", norm_cdf),
    ("norm_ppf", norm_ppf),
    ("logistic_sigmoid", logistic_sigmoid),
    ("logit", logit),
    ("hill_eq", hill_eq),
    ("michaelis_menten", michaelis_menten),
    ("kl_term", kl_term),
    ("shannon_term", shannon_term),
    ("gammainc_reg", gammainc_reg),
    ("betainc_reg", betainc_reg),
]:
    setattr(math, _fn_name, _fn_obj)


class SimulationBuffer:
    """Lightweight buf wrapper exposing .data/.size/.dt/.steps to kernels."""

    def __init__(self, data, dt):
        self.data = list(data)
        self.size = len(self.data)
        self.dt = dt
        self.steps = 0
        self.diag = [0.0] * 8

    def __getitem__(self, index):
        return self.data[index]

    def __setitem__(self, index, value):
        self.data[index] = value


py_path, entry, initial_json, dt, steps = (
    sys.argv[1], sys.argv[2], sys.argv[3], float(sys.argv[4]), int(sys.argv[5]))
trace_slots = json.loads(sys.argv[6]) if len(sys.argv) > 6 else []
cpu_s = int(sys.argv[7]) if len(sys.argv) > 7 else 30
as_bytes = int(sys.argv[8]) if len(sys.argv) > 8 else 2 * 1024 ** 3

with open(py_path, encoding="utf-8") as _fh:
    src = _fh.read()
_code = compile(src, py_path, "exec")
_apply_posix_rlimits(cpu_s, as_bytes)

# ---- strict audit hook: no file writes, processes, network, ctypes, or foreign imports ----------
_ALLOWED_IMPORTS = {"math", "json", "time", "traceback", "linecache"}
_DENY_PREFIXES = ("subprocess.", "os.exec", "os.spawn", "os.posix_spawn", "os.system", "os.fork",
                  "os.forkpty", "os.popen", "os.remove", "os.rmdir", "os.mkdir", "os.rename",
                  "os.replace", "os.chmod", "os.chown", "os.symlink", "os.link", "os.truncate",
                  "os.kill", "shutil.", "socket.", "ctypes.", "winreg.", "webbrowser.", "urllib.",
                  "http.", "ftplib.", "smtplib.", "multiprocessing.", "pty.", "_winapi.",
                  "msvcrt.", "mmap.")
_WRITE_FLAGS = 0o1 | 0o2 | 0o100 | 0o1000 | 0o2000
def _audit(event, args):
    if event == "open":
        mode = args[1] if len(args) > 1 else None
        flags = args[2] if len(args) > 2 and isinstance(args[2], int) else 0
        if (isinstance(mode, str) and any(c in mode for c in "wax+")) or (flags & _WRITE_FLAGS):
            raise PermissionError("ISOLATION_DENIED: open-for-write")
        return
    if event == "import":
        if str(args[0]).split(".")[0] not in _ALLOWED_IMPORTS:
            raise ImportError("ISOLATION_IMPORT_DENIED: " + str(args[0]))
        return
    if event.startswith(_DENY_PREFIXES) or event in ("ctypes.dlopen", "ctypes.dlsym"):
        raise PermissionError("ISOLATION_DENIED: " + event)
sys.addaudithook(_audit)

namespace = {"__name__": "hypo_kernel_fallback", "math": math,
             "clamp": clamp, "clip": clip, "sign": sign, "sgn": sgn,
             "sq": sq, "lerp": lerp, "safe_div": safe_div,
             "sqrt": math.sqrt, "sin": math.sin, "cos": math.cos,
             "tan": math.tan, "asin": math.asin, "acos": math.acos,
             "atan": math.atan, "atan2": math.atan2, "sinh": math.sinh,
             "cosh": math.cosh, "tanh": math.tanh, "erf": math.erf, "erfc": math.erfc, "exp": math.exp,
             "log": math.log, "log2": math.log2, "log10": math.log10,
             "floor": math.floor, "ceil": math.ceil, "fabs": math.fabs,
             "isfinite": math.isfinite, "isnan": math.isnan,
             "isinf": math.isinf, "pi": math.pi, "e": math.e, "e_euler": math.e}
for _n in ("invar_splitmix64_stateless", "invar_rand_u01", "invar_rand_normal",
           "invar_rand_poisson", "invar_rand_binomial", "welford_mean_update",
           "welford_m2_update", "welford_cov_update", "norm_cdf", "norm_ppf",
           "logistic_sigmoid", "logit", "hill_eq", "michaelis_menten", "kl_term",
           "shannon_term", "gammainc_reg", "betainc_reg"):
    namespace[_n] = globals()[_n]
exec(_code, namespace)  # child-process only; the kernel already passed the AST allow-list
fn = namespace.get(entry)
if fn is None:
    raise SystemExit("entry function %r not found in module" % (entry,))

initial = [float(v) for v in json.loads(initial_json)]
orig_n = len(initial)
if "[62]" in src and len(initial) < 64:
    initial = initial + [0.0] * (64 - len(initial))
buf = SimulationBuffer(initial, dt)
trace_min = list(initial[:orig_n])
trace_max = list(initial[:orig_n])
trace_values = []
first_nonfinite = -1
start = time.perf_counter()
for step in range(steps):
    prev_steps = buf.steps
    buf.diag[6] = buf.diag[7] = 0.0
    fn(buf, dt)
    if trace_slots:
        trace_values.append([buf.data[i] for i in trace_slots])
    buf.diag[0] += 1
    buf.diag[3 if buf.diag[7] else 2 if buf.diag[6] > 1e-12 else 1] += 1
    buf.diag[5] = max(buf.diag[5], buf.diag[6])
    if buf.steps == prev_steps:
        buf.steps += 1
    for i in range(orig_n):
        v = buf.data[i]
        if v < trace_min[i]:
            trace_min[i] = v
        if v > trace_max[i]:
            trace_max[i] = v
        if first_nonfinite < 0 and not math.isfinite(v):
            first_nonfinite = step
    if first_nonfinite >= 0:
        break
run_ms = (time.perf_counter() - start) * 1000.0
state = [float(v) for v in buf.data[:orig_n]]
finite = all(math.isfinite(v) for v in state)
sys.stdout.write(json.dumps({"state": state, "steps": int(buf.steps), "finite": finite,
                  "diag": buf.diag, "trace_values": trace_values,
                  "trace_min": trace_min, "trace_max": trace_max,
                  "first_nonfinite_step": first_nonfinite,
                  "execution_time_ms": run_ms}) + "\n")
sys.stdout.flush()
'''


class IsolatedKernelRunner:
    """Executes guard-passed Python kernels in an OS-isolated child interpreter."""

    def __init__(self, workspace: Optional[Path] = None):
        self.workspace = Path(workspace).expanduser().resolve() if workspace is not None else None
        if self.workspace is not None:
            self.workspace.mkdir(parents=True, exist_ok=True)

    # -- entry-point naming -------------------------------------------------------------------
    @staticmethod
    def resolve_entry(entry: str, kernel_mode: str = RK4_ODE) -> str:
        """Normalise the entry symbol for a kernel mode (``execute_custom_step`` aliases)."""
        if kernel_mode not in KERNEL_MODES:
            raise ValueError(f"unknown kernel_mode {kernel_mode!r}")
        if entry in ("execute_custom_step", "step_custom"):
            return "execute_custom_step"
        return entry

    @staticmethod
    def python_entry_name(entry: str) -> str:
        """Map an entry symbol to the module-level Python function."""
        if entry in ("execute_step", "execute_custom_step", "step_custom"):
            return "simulation_step"
        if entry.startswith("execute_"):
            return entry[len("execute_"):]
        return entry

    def cleanup_scratch(self) -> None:
        """No build artefacts are produced; kept for API compatibility."""

    # -- native fast path (sealed SciIR only) ---------------------------------------------------
    @staticmethod
    def run_native_sciir(archetype: str, sciir_json: str) -> Dict[str, Any]:
        """Dispatch a sealed SciIR document to the native Rust solver for ``archetype``."""
        from hypo_verify import _native

        table = {
            "ODE_PDE": _native.py_solve_sciir_ode,
            "MONTE_CARLO": _native.py_solve_sciir_mc,
            "FIXED_POINT": _native.py_solve_sciir_fixed_point,
            "PARAM_SWEEP": _native.py_solve_sciir_sweep,
            "ALGEBRAIC_CLOSURE": _native.py_solve_sciir_sweep,
        }
        solver = table.get(str(archetype))
        if solver is None:
            raise KernelExecutionError(f"no native solver for archetype {archetype!r}")
        try:
            return json.loads(solver(sciir_json))
        except ValueError as exc:
            raise KernelExecutionError(f"native SciIR solver failed: {exc}") from exc

    # -- isolated Python execution --------------------------------------------------------------
    def run_python(self, python_code: str, initial_state: List[float], dt: float,
                   steps: int, entry: str = "execute_step",
                   timeout_seconds: float = 30.0,
                   max_memory_mb: int = 1024,
                   kernel_mode: str = RK4_ODE,
                   trace_slots: tuple[int, ...] = ()) -> Dict[str, object]:
        """Execute ``entry`` for exactly ``steps`` iterations against a ``SimulationBuffer``."""
        start = time.perf_counter()
        if any(type(i) is not int or not 0 <= i < len(initial_state) for i in trace_slots):
            raise ValueError("trace slots must address the initial state")
        entry = self.resolve_entry(entry, kernel_mode)
        func_name = self.python_entry_name(entry)
        violations = kernel_allowlist_violations(python_code, entry_function=func_name)
        if violations:
            raise IsolationViolation("; ".join(violations))
        key = hashlib.blake2b(python_code.encode(), digest_size=16).hexdigest()
        run_dir = Path(tempfile.mkdtemp(prefix="hypo-pykernel-", dir=str(self.workspace) if self.workspace else None))
        try:
            kernel_path = run_dir / "kernel.py"
            kernel_path.write_text(python_code, encoding="utf-8")
            runner = run_dir / "runner.py"
            runner.write_text(_PY_RUNNER_SOURCE, encoding="utf-8")
            cpu_limit = max(5, int(math.ceil(timeout_seconds)) + 5)
            mem_bytes = max(256, int(max_memory_mb)) * 1024 * 1024 + 512 * 1024 * 1024
            as_bytes = max(mem_bytes, 2048 * 1024 * 1024)
            argv = [_direct_python_executable(), "-I", str(runner), str(kernel_path), func_name,
                    json.dumps([float(v) for v in initial_state]),
                    str(float(dt)), str(int(steps)), json.dumps(list(trace_slots)),
                    str(cpu_limit), str(as_bytes)]
            with _WindowsJobObject(memory_limit_mb=as_bytes // (1024 * 1024),
                                   cpu_time_limit_s=cpu_limit, active_process_limit=1) as job:
                try:
                    proc = subprocess.Popen(
                        argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        text=True, encoding="utf-8", cwd=str(run_dir), env=_sanitized_child_env())
                except OSError as exc:
                    raise KernelExecutionError(f"python kernel runner failed to start: {exc}") from exc
                job.assign(proc)
                try:
                    stdout, stderr = proc.communicate(timeout=timeout_seconds + 10)
                except subprocess.TimeoutExpired as exc:
                    proc.kill()
                    proc.communicate()
                    raise KernelExecutionError(
                        f"python kernel timed out after {timeout_seconds:.1f}s", timed_out=True) from exc
            wall_ms = (time.perf_counter() - start) * 1000.0
        finally:
            shutil.rmtree(run_dir, ignore_errors=True)
        if proc.returncode != 0:
            tail = (stderr or "").strip()[-1500:]
            lowered = tail.lower()
            if "memoryerror" in lowered or "cannot allocate" in lowered:
                raise KernelExecutionError(
                    f"python kernel exceeded memory budget ({max_memory_mb} MB):\n{tail}")
            raise KernelExecutionError(
                f"python kernel failed (rc={proc.returncode}):\n{tail}", returncode=proc.returncode)
        try:
            payload = json.loads((stdout or "").strip().splitlines()[-1])
        except (json.JSONDecodeError, IndexError) as exc:
            raise KernelExecutionError(
                f"python kernel produced no valid result: {(stdout or '')[-500:]}") from exc
        state = [float(v) for v in payload["state"]]
        finite = bool(payload.get("finite", True)) and all(math.isfinite(v) for v in state)
        return {
            "state": state,
            "trace_values": payload.get("trace_values", []),
            "steps": int(payload.get("steps", steps)),
            "diag": [float(v) for v in payload["diag"]],
            "finite": finite,
            "trace_min": [float(v) for v in payload.get("trace_min", state)],
            "trace_max": [float(v) for v in payload.get("trace_max", state)],
            "first_nonfinite_step": int(payload.get("first_nonfinite_step", -1)),
            "execution_time_ms": max(0.0, float(payload.get("execution_time_ms", 0.0))),
            "run_ms": wall_ms,
            "compile_ms": 0.0,
            "fallback": "python",
            "bundle_hash": key,
        }
