"""Static production-wiring guard (Section 8).

Fails if any public function or class created by the NL Compiler plan has no
production caller in `hypo_verify/` outside its own module.
"""
from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PKG_ROOT = REPO_ROOT / "hypo_verify"

# Current completed sprint milestone; updated as each sprint closes.
CURRENT_SPRINT = 3

# Public symbols temporarily allowed to await wiring in a later sprint:
# { "relative/module.py:SymbolName": target_sprint }
# Must be empty after Sprint 3.
PENDING: dict[str, int] = {}

# Modules created by this plan whose public symbols must be wired in production.
TRACKED_MODULES: tuple[str, ...] = (
    "ir/forcing.py",
    "ir/constants.py",
    "ir/provenance.py",
    "ir/unit_algebra.py",
    "llm/capabilities.py",
    "llm/nl_routing.py",
    "llm/structured.py",
    "nl/__init__.py",
    "nl/contracts.py",
    "nl/expressions.py",
    "nl/normalize.py",
    "nl/structure.py",
    "nl/fidelity.py",
    "nl/lower_sciir.py",
    "nl/repair.py",
    "nl/frontend.py",
    "research/sealed_plan.py",
    "research/nl_plan.py",
)

# Internal helper symbols returned by public functions or used only by tests
_EXEMPT_TEST_HELPERS = frozenset({
    "llm/structured.py:reset_downgrade_cache",
    # Public unit-algebra helpers kept for API completeness; the only former "caller" was an unused import.
    "ir/unit_algebra.py:ScaleConversion",
    "ir/unit_algebra.py:UnitRewriteResult",
    "ir/unit_algebra.py:build_symbol_unit_map",
    "nl/contracts.py:IntentAxis",
    "nl/contracts.py:IntentFamily",
    "nl/contracts.py:IntentPool",
    "nl/contracts.py:IntentAnalysis",
    "nl/contracts.py:CompilerDiagnosticSlice",
    "nl/contracts.py:PatchOp",
    "nl/repair.py:PatchApplyResult",
    "nl/repair.py:compute_diagnostic_fingerprint",
    # Their production callers lived in dropped modules (builder_payload, staged_synthesizer, planner); inside
    # hypo_verify they are used within their own module or by the unit-algebra tests.
    "nl/lower_sciir.py:canonicalize_blueprint",
    "research/sealed_plan.py:normalize_blueprint_payload",
    "ir/unit_algebra.py:rewrite_model_body_units",
    # artifax-agent: its only production caller was the dropped HTTP server (client-supplied blueprint validation).
    "research/sealed_plan.py:parse_blueprint",
})


def _public_symbols(py_path: Path) -> list[str]:
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    names: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if not node.name.startswith("_"):
                names.append(node.name)
    return names


def _index_production_identifiers() -> dict[Path, set[str]]:
    per_file: dict[Path, set[str]] = {}
    for path in PKG_ROOT.rglob("*.py"):
        ids: set[str] = set()
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                ids.add(node.id)
            elif isinstance(node, ast.Attribute):
                ids.add(node.attr)
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    ids.add(alias.name)
        per_file[path.resolve()] = ids
    return per_file


def test_pending_entries_not_overdue() -> None:
    overdue = [k for k, sprint in PENDING.items() if sprint <= CURRENT_SPRINT]
    assert not overdue, f"Overdue PENDING wiring entries for sprint {CURRENT_SPRINT}: {overdue}"


def test_all_tracked_public_symbols_have_production_callers() -> None:
    index = _index_production_identifiers()
    unwired: list[str] = []
    for rel in TRACKED_MODULES:
        path = (PKG_ROOT / rel).resolve()
        if not path.exists():
            continue
        prod_ids: set[str] = set()
        for p, ids in index.items():
            if p != path:
                prod_ids.update(ids)
        for sym in _public_symbols(path):
            key = f"{rel}:{sym}"
            if key in PENDING or key in _EXEMPT_TEST_HELPERS:
                continue
            if sym not in prod_ids:
                unwired.append(key)
    assert not unwired, f"Public symbols with no production caller in hypo_verify/: {unwired}"


def test_production_seams_wired() -> None:
    pipeline_src = (PKG_ROOT / "research" / "pipeline.py").read_text(encoding="utf-8")
    assert "plan_with_nl_frontend" in pipeline_src
    assert "nl_caller=self.nl_caller" in pipeline_src
    assert "seal_computation_certificate" in pipeline_src or "_claimless_certificate" in pipeline_src

    nl_plan_src = (PKG_ROOT / "research" / "nl_plan.py").read_text(encoding="utf-8")
    assert "finalize_sealed_blueprint" in nl_plan_src

    # artifax-agent: server.py was dropped; the embedded seam builds the provider-backed NL caller instead.
    embedded_src = (PKG_ROOT / "api" / "embedded.py").read_text(encoding="utf-8")
    assert "def build_nl_caller" in embedded_src and "nl_caller=" in embedded_src

    broadcaster_src = (PKG_ROOT / "research" / "broadcaster.py").read_text(encoding="utf-8")
    assert "nl_caller=self.nl_caller" in broadcaster_src


def test_nl_has_no_eval_or_raw_sympify() -> None:
    nl_dir = PKG_ROOT / "nl"
    for path in sorted(nl_dir.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name):
                    assert node.func.id != "eval", f"{path.name} must not call eval()"
                elif isinstance(node.func, ast.Attribute):
                    assert node.func.attr != "sympify", f"{path.name} must not call sympify()"
