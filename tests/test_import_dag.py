"""Layer DAG enforcement (spec section 1.3): acyclic layers, zero dropped-subsystem imports, hardened modules.

Layers (an arrow means "may import"): config/schemas/algorithms -> ir -> llm (independent leaf) -> nl -> runtime ->
verification/compiler -> research -> server -> cli. The checks below pin the four hard invariants plus a repo-wide
guard that no module of the legacy coding-agent product (or its package name) can creep back in.
"""
from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PKG_ROOT = REPO_ROOT / "hypo_verify"
PKG = "hypo_verify"
LEGACY_PKG = "invar" + "_agent"  # the pre-extraction package name; must never reappear

IR_LEAF_MODULES = (
    "units", "unit_algebra", "constants", "forcing", "provenance", "expr_ast", "function_registry",
    "schema", "ihcg_bridge", "typechecker", "state_family", "json_recovery", "capabilities",
)

FORBIDDEN_FOR_IR_LEAVES = (f"{PKG}.research", f"{PKG}.nl", f"{PKG}.runtime", f"{PKG}.server")
FORBIDDEN_FOR_LLM = (f"{PKG}.ir", f"{PKG}.nl", f"{PKG}.research", f"{PKG}.server")
FORBIDDEN_FOR_NL = (f"{PKG}.research", f"{PKG}.runtime", f"{PKG}.server")
FORBIDDEN_FOR_RUNTIME = (f"{PKG}.research", f"{PKG}.server", f"{PKG}.cli")
FORBIDDEN_FOR_RESEARCH = (f"{PKG}.server", f"{PKG}.cli")

# Subsystems of the legacy product that were deliberately dropped; nothing may import them (even lazily).
DROPPED_SUBSYSTEMS = (
    "builder", "healing", "copilot", "uast", "transpiler", "overlay", "core", "scheduler", "sandbox", "guards",
    "terminal", "context", "cache", "orchestrator", "environment", "export", "_fallback", "shbt_federation",
)
DROPPED_MODULES = ("research.planner", "research.state_machine", "nl.engine", "nl.builder_payload",
                   "runtime.cabi_bridge", "context_compactor")
DROPPED_THIRD_PARTY = ("libcst",)

# In-process exec() of kernel text is allowed only inside the isolated child-process workers.
EXEC_ALLOWED = {"runtime/_smoke_worker.py", "runtime/research_reference.py"}


def _py_files(sub: str = ""):
    base = PKG_ROOT / sub if sub else PKG_ROOT
    return sorted(p for p in base.rglob("*.py") if "__pycache__" not in p.parts)


def _resolve(py_path: Path, node: ast.ImportFrom) -> str:
    if node.level == 0:
        return node.module or ""
    parts = list(py_path.relative_to(REPO_ROOT).parts[:-1])  # package of the importing module
    parts = parts[: len(parts) - (node.level - 1)] if node.level > 1 else parts
    if node.module:
        parts += node.module.split(".")
    return ".".join(parts)


def _imports(py_path: Path, *, top_level_only: bool) -> list[tuple[str, int]]:
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    nodes = tree.body if top_level_only else list(ast.walk(tree))
    found: list[tuple[str, int]] = []
    for node in nodes:
        if isinstance(node, ast.Import):
            found.extend((alias.name, node.lineno) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = _resolve(py_path, node)
            found.append((base, node.lineno))
            # `from . import x` / `from pkg import sub` may name a submodule
            found.extend((f"{base}.{alias.name}", node.lineno) for alias in node.names if alias.name != "*")
    return found


def _violations(paths, forbidden, *, top_level_only=True) -> list[str]:
    out = []
    for path in paths:
        for imp, line in _imports(path, top_level_only=top_level_only):
            for bad in forbidden:
                if imp == bad or imp.startswith(bad + "."):
                    out.append(f"{path.relative_to(REPO_ROOT).as_posix()}:{line} imports {imp}")
    return sorted(set(out))


@pytest.mark.parametrize("leaf", [f"{PKG}.ir.units", f"{PKG}.ir.schema", f"{PKG}.ir.unit_algebra", f"{PKG}.ir.provenance"])
def test_fresh_interpreter_ir_leaf_loads_no_upper_layers(leaf: str) -> None:
    code = (
        f"import sys, importlib; importlib.import_module({leaf!r}); "
        f"bad = [m for m in sys.modules if m.startswith(({PKG + '.research'!r}, {PKG + '.nl'!r}, {PKG + '.runtime'!r}, {PKG + '.server'!r}))]; "
        "assert not bad, f'Forbidden modules loaded: {bad}'"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False, cwd=REPO_ROOT)
    assert proc.returncode == 0, f"Import DAG violation for {leaf}:\n{proc.stderr}"


def test_ir_leaf_modules_have_no_upper_layer_imports() -> None:
    paths = [PKG_ROOT / "ir" / f"{m}.py" for m in IR_LEAF_MODULES]
    assert all(p.exists() for p in paths), [p.name for p in paths if not p.exists()]
    assert not _violations(paths, FORBIDDEN_FOR_IR_LEAVES, top_level_only=False)


def test_llm_layer_imports_no_ir_nl_research_or_server() -> None:
    assert not _violations(_py_files("llm"), FORBIDDEN_FOR_LLM, top_level_only=False)


def test_nl_layer_imports_no_research_runtime_or_server() -> None:
    assert _py_files("nl"), "nl/ must exist"
    assert not _violations(_py_files("nl"), FORBIDDEN_FOR_NL, top_level_only=True)


def test_runtime_never_imports_research_or_server() -> None:
    assert not _violations(_py_files("runtime"), FORBIDDEN_FOR_RUNTIME, top_level_only=True)


def test_research_layer_never_imports_server_or_cli() -> None:
    assert not _violations(_py_files("research"), FORBIDDEN_FOR_RESEARCH, top_level_only=False)


def test_no_dropped_subsystem_imports_anywhere() -> None:
    bad_prefixes = [f"{PKG}.{name}" for name in DROPPED_SUBSYSTEMS] + [f"{PKG}.{name}" for name in DROPPED_MODULES]
    bad_prefixes += list(DROPPED_THIRD_PARTY) + [LEGACY_PKG]
    problems = _violations(_py_files(), tuple(bad_prefixes), top_level_only=False)
    assert not problems, "dropped subsystem imported:\n" + "\n".join(problems)


def test_dropped_subsystem_directories_do_not_exist() -> None:
    present = [n for n in DROPPED_SUBSYSTEMS if (PKG_ROOT / n).exists() or (PKG_ROOT / f"{n}.py").exists()]
    assert not present, f"dropped subsystems reappeared: {present}"


def test_package_has_no_legacy_name_or_host_paths() -> None:
    pattern = re.compile(rf"{LEGACY_PKG}|{LEGACY_PKG.replace(chr(95), chr(45))}|[A-Za-z]:\\Users\\|/home/[a-z]|/Users/[A-Za-z]")
    hits = []
    for path in _py_files():
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if pattern.search(line):
                hits.append(f"{path.relative_to(REPO_ROOT).as_posix()}:{number}")
    assert not hits, hits


def test_no_eval_or_raw_sympify_in_hardened_modules() -> None:
    for rel in ("ir/state_family.py", "research/fidelity.py", "research/safe_expr.py", "research/invariants.py"):
        tree = ast.parse((PKG_ROOT / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name):
                    assert node.func.id not in ("eval", "exec"), f"{rel} must not call {node.func.id}()"
                elif isinstance(node.func, ast.Attribute):
                    assert node.func.attr != "sympify", f"{rel} must not call sympify() on strings"


def test_exec_and_eval_only_inside_isolated_workers() -> None:
    offenders = []
    for path in _py_files():
        rel = path.relative_to(PKG_ROOT).as_posix()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("exec", "eval"):
                if rel not in EXEC_ALLOWED:
                    offenders.append(f"{rel}:{node.lineno} {node.func.id}()")
    assert not offenders, offenders


# =====================================================================================================================
# artifax-agent six-layer acyclic DAG (ARTIFAX spec section 1.5): Layers 0-5 across hypo_verify/ and artifax_agent/
# =====================================================================================================================
ARTIFAX_ROOT = REPO_ROOT / "artifax_agent"
ARTIFAX = "artifax_agent"

_HV_LAYERS = {
    "": 0, "_native": 0, "ir": 0, "config": 0, "redact": 0, "latex_normalizer": 0, "algorithms": 0, "schemas": 0,
    "llm": 1, "nl": 1, "runtime": 1, "verification": 1, "compiler": 1,
    "research": 2, "api": 2,
    "cli": 5,
}
_AX_LAYERS = {
    "": 0, "schemas": 0, "storage": 0,
    "sandbox": 1, "extensions": 1,
    "falsum_seam": 2, "composition": 2, "sim": 2,
    "governance": 3, "consistency": 3,
    "control": 4,
    "docs_writer": 5, "cli": 5, "__main__": 5, "service": 5, "web": 5,
}
_AX_MODULE_LAYERS = {
    "artifax_agent.extensions.shbt.loader": 1,
    "artifax_agent.extensions.shbt.router": 2,
    "artifax_agent.extensions.shbt.no_go_gate": 3,
}
#: Function-level (lazy) upward imports that already exist in the cloned Falsum core. Pinned exactly: a new lazy upward
#: edge anywhere fails the gate. Top-level imports are never allowed to point upward.
PINNED_LAZY_UPWARD_EDGES = {
    ("hypo_verify", "hypo_verify.research.meaningfulness"),
    ("hypo_verify.ir.lower", "hypo_verify.research.claim_ledger"),
    ("hypo_verify.ir.lower", "hypo_verify.research.claims"),
    ("hypo_verify.ir.lower", "hypo_verify.research.formal_evidence"),
    ("hypo_verify.ir.lower", "hypo_verify.research.meaningfulness"),
    ("hypo_verify.ir.lower", "hypo_verify.research.pilot_domain"),
    ("hypo_verify.ir.lower", "hypo_verify.research.search"),
    ("hypo_verify.ir.lower", "hypo_verify.research.slot_schema"),
    ("hypo_verify.ir.lower", "hypo_verify.runtime.kernel_runner"),
    ("hypo_verify.runtime.purity", "hypo_verify.research.meaningfulness"),
}
#: Deterministic compiler / gate packages must never reach the LLM control plane or any LLM client.
DETERMINISTIC_PACKAGES = ("sim", "consistency", "composition", "extensions")
DETERMINISTIC_FORBIDDEN = (f"{ARTIFAX}.control", f"{PKG}.llm", "openai", "httpx")

#: exec/eval/compile/sympify: only Falsum's two OS-isolated workers may execute code; the remaining frozen-core call
#: sites (syntax-only compile(), sympify of internally unparsed ASTs) are pinned by exact count so none can be added.
EXEC_WORKERS = {"hypo_verify/runtime/_smoke_worker.py", "hypo_verify/runtime/research_reference.py"}
PINNED_LEGACY_CALLS = {
    ("hypo_verify/research/vault.py", "compile"): 1,
    ("hypo_verify/research/claim_ledger.py", "sympify"): 2,
    ("hypo_verify/research/claims.py", "sympify"): 4,
    ("hypo_verify/research/default_verification.py", "sympify"): 8,
    ("hypo_verify/research/stochastic_equilibrium.py", "sympify"): 14,
}


def _module_name(path: Path) -> str:
    parts = list(path.relative_to(REPO_ROOT).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _layer(module: str) -> int | None:
    if module in _AX_MODULE_LAYERS:
        return _AX_MODULE_LAYERS[module]
    parts = module.split(".")
    table = _HV_LAYERS if parts[0] == PKG else _AX_LAYERS if parts[0] == ARTIFAX else None
    if table is None:
        return None
    return table.get(parts[1] if len(parts) > 1 else "")


def _all_modules() -> dict[str, Path]:
    files = [p for root in (PKG_ROOT, ARTIFAX_ROOT) for p in root.rglob("*.py") if "__pycache__" not in p.parts]
    return {_module_name(p): p for p in sorted(files)}


def _edges(modules: dict[str, Path]) -> list[tuple[str, str, bool, int]]:
    """(importer, imported internal module, is_top_level, line)."""
    out = []
    for name, path in modules.items():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        top = {id(n) for n in tree.body}
        is_pkg = path.name == "__init__.py"
        pkg_parts = name.split(".") if is_pkg else name.split(".")[:-1]
        for node in ast.walk(tree):
            targets: list[str] = []
            if isinstance(node, ast.Import):
                targets = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    base_parts = pkg_parts[: len(pkg_parts) - (node.level - 1)]
                    base = ".".join(base_parts + ([node.module] if node.module else []))
                else:
                    base = node.module or ""
                targets = [base] + [f"{base}.{a.name}" for a in node.names if a.name != "*"]
            for t in targets:
                if not (t.startswith(PKG) or t.startswith(ARTIFAX)):
                    continue
                while t not in modules and "." in t:
                    t = t.rsplit(".", 1)[0]
                if t in modules and t != name and not name.startswith(t + "."):  # child -> own parent package is benign
                    out.append((name, t, id(node) in top, node.lineno))
    return out


def test_every_artifax_and_falsum_module_maps_to_one_layer() -> None:
    unmapped = sorted(m for m in _all_modules() if _layer(m) is None)
    assert not unmapped, f"modules without a layer: {unmapped}"


def test_six_layer_dag_has_no_upward_import() -> None:
    modules = _all_modules()
    bad = []
    for src, dst, top_level, line in _edges(modules):
        if _layer(src) < _layer(dst):  # type: ignore[operator]
            lazy_pinned = (not top_level) and (src, dst) in PINNED_LAZY_UPWARD_EDGES
            if src.startswith(ARTIFAX) or top_level or not lazy_pinned:
                bad.append(f"{src}:{line} (L{_layer(src)}) -> {dst} (L{_layer(dst)})")
    assert not bad, "upward imports:\n" + "\n".join(sorted(set(bad)))


def test_pinned_lazy_edges_still_exist_so_the_allowlist_cannot_go_stale() -> None:
    live = {(s, d) for s, d, top, _ in _edges(_all_modules()) if not top}
    assert PINNED_LAZY_UPWARD_EDGES <= live, sorted(PINNED_LAZY_UPWARD_EDGES - live)


def test_module_import_graph_is_acyclic() -> None:
    modules = _all_modules()
    graph: dict[str, set[str]] = {m: set() for m in modules}
    for src, dst, top_level, _ in _edges(modules):
        # artifax_agent: every import counts (lazy too). hypo_verify: top-level imports (lazy edges are pinned above).
        if top_level or src.startswith(ARTIFAX):
            graph[src].add(dst)
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    cycles: list[list[str]] = []
    counter = [0]

    def strongconnect(root: str) -> None:  # iterative Tarjan
        work = [(root, iter(sorted(graph[root])))]
        index[root] = low[root] = counter[0]
        counter[0] += 1
        stack.append(root)
        on_stack.add(root)
        while work:
            v, it = work[-1]
            advanced = False
            for w in it:
                if w not in index:
                    index[w] = low[w] = counter[0]
                    counter[0] += 1
                    stack.append(w)
                    on_stack.add(w)
                    work.append((w, iter(sorted(graph[w]))))
                    advanced = True
                    break
                if w in on_stack:
                    low[v] = min(low[v], index[w])
            if advanced:
                continue
            work.pop()
            if work:
                low[work[-1][0]] = min(low[work[-1][0]], low[v])
            if low[v] == index[v]:
                comp = []
                while True:
                    w = stack.pop()
                    on_stack.discard(w)
                    comp.append(w)
                    if w == v:
                        break
                if len(comp) > 1:
                    cycles.append(sorted(comp))

    for m in sorted(graph):
        if m not in index:
            strongconnect(m)
    assert not cycles, f"import cycles: {cycles}"


def test_hypo_verify_never_imports_artifax_agent() -> None:
    problems = _violations(_py_files(), (ARTIFAX,), top_level_only=False)
    assert not problems, "one-way seam broken:\n" + "\n".join(problems)


def test_deterministic_packages_never_import_control_or_llm() -> None:
    paths = [p for sub in DETERMINISTIC_PACKAGES for p in sorted((ARTIFAX_ROOT / sub).rglob("*.py"))]
    assert paths, "deterministic packages must exist"
    problems = _violations(paths, DETERMINISTIC_FORBIDDEN, top_level_only=False)
    assert not problems, "\n".join(problems)


def _code_exec_calls(path: Path) -> list[tuple[str, int]]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Name) and f.id in ("exec", "eval", "compile", "sympify", "__import__"):
                found.append((f.id, node.lineno))
            elif isinstance(f, ast.Attribute) and f.attr in ("sympify", "parse_expr") and ast.unparse(f).startswith(("sp.", "sympy.")):
                found.append((f.attr, node.lineno))
            elif isinstance(f, ast.Attribute) and f.attr in ("exec", "eval") and isinstance(f.value, ast.Name) and f.value.id == "builtins":
                found.append((f.attr, node.lineno))
    return found


def test_zero_in_process_code_execution_outside_the_isolated_workers() -> None:
    counts: dict[tuple[str, str], int] = {}
    bad = []
    for root in (PKG_ROOT, ARTIFAX_ROOT):
        for path in sorted(root.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            rel = path.relative_to(REPO_ROOT).as_posix()
            if rel in EXEC_WORKERS:
                continue
            for name, line in _code_exec_calls(path):
                if rel.startswith(ARTIFAX):
                    bad.append(f"{rel}:{line} calls {name}()")
                else:
                    counts[(rel, name)] = counts.get((rel, name), 0) + 1
    for key, n in counts.items():
        if PINNED_LEGACY_CALLS.get(key) != n:
            bad.append(f"{key[0]} calls {key[1]}() {n} times (pinned: {PINNED_LEGACY_CALLS.get(key, 0)})")
    assert not bad, "\n".join(bad)


def test_artifax_never_imports_excluded_invar_subsystems() -> None:
    """invar-agent code is never imported (only re-implemented patterns), and no artifax package reuses an excluded name."""
    excluded = {"uast", "transpiler", "healing", "overlay", "scheduler", "copilot", "core", "state_machine", "emitters"}
    hits = []
    for path in sorted(ARTIFAX_ROOT.rglob("*.py")):
        for imp, line in _imports(path, top_level_only=False):
            parts = imp.split(".")
            if parts[0] == LEGACY_PKG or (parts[0] == ARTIFAX and (set(parts[1:]) & excluded or any(
                    p.startswith(("goi_", "hin_")) for p in parts[1:]))):
                hits.append(f"{path.relative_to(REPO_ROOT).as_posix()}:{line} imports {imp}")
    assert not hits, hits


def test_artifax_has_no_host_paths_or_legacy_name() -> None:
    pattern = re.compile(rf"{LEGACY_PKG}|[A-Za-z]:\\Users\\|/home/[a-z]|/Users/[A-Za-z]")
    hits = []
    for path in sorted(ARTIFAX_ROOT.rglob("*.py")):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if pattern.search(line):
                hits.append(f"{path.relative_to(REPO_ROOT).as_posix()}:{number}")
    assert not hits, hits
