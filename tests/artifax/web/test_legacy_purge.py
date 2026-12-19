"""Mechanical legacy-purge verification (§2.5 scans 1, 2, 3, and 5)."""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
STATIC_DIR = REPO_ROOT / "artifax_agent" / "static"
WEB_DIR = REPO_ROOT / "artifax_agent" / "web"
SERVICE_DIR = REPO_ROOT / "artifax_agent" / "service"

LEGACY_RE = re.compile(
    r"(?i)\b(falsum|invar|hypothes[ei]s|research vault|supported targets|literature|clopper|vault explorer)\b"
)


def test_scan1_static_spa_has_zero_legacy_terms() -> None:
    hits = []
    for name in ("index.html", "app.js", "styles.css"):
        path = STATIC_DIR / name
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            m = LEGACY_RE.search(line)
            if m:
                hits.append(f"{name}:{lineno} matched {m.group(0)!r}")
    assert not hits, "legacy UI strings found:\n" + "\n".join(hits)


def test_scan2_python_web_and_service_string_literals_have_zero_legacy_terms() -> None:
    hits = []
    for root in (WEB_DIR, SERVICE_DIR):
        for path in sorted(root.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            # Collect docstring nodes to exclude them per §2.5
            doc_nodes: set[int] = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    if (
                        node.body
                        and isinstance(node.body[0], ast.Expr)
                        and isinstance(node.body[0].value, ast.Constant)
                        and isinstance(node.body[0].value.value, str)
                    ):
                        doc_nodes.add(id(node.body[0].value))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in doc_nodes:
                    m = LEGACY_RE.search(node.value)
                    if m:
                        hits.append(f"{path.relative_to(REPO_ROOT)}:{node.lineno} matched {m.group(0)!r}")
    assert not hits, "legacy string literals found:\n" + "\n".join(hits)


def test_scan3_dom_ids_cross_check() -> None:
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    css = (STATIC_DIR / "styles.css").read_text(encoding="utf-8")

    html_ids = set(re.findall(r'\bid="([a-zA-Z0-9_-]+)"', html))
    js_ids = set(re.findall(r"\$\(\s*'([a-zA-Z0-9_-]+)'\s*\)", js)) | set(
        re.findall(r"getElementById\(\s*'([a-zA-Z0-9_-]+)'\s*\)", js)
    )
    css_ids = set(re.findall(r"#([a-zA-Z][a-zA-Z0-9_-]*)", css))

    missing_in_html = sorted(js_ids - html_ids)
    assert not missing_in_html, f"app.js references missing HTML ids: {missing_in_html}"
    unreferenced = sorted(html_ids - js_ids - css_ids)
    assert not unreferenced, f"index.html has unreferenced dead ids: {unreferenced}"


def test_scan5_exact_32_route_inventory(app) -> None:
    expected = {
        ("GET", "/api/v1/health"),
        ("GET", "/api/v1/config"),
        ("GET", "/api/v1/capabilities"),
        ("POST", "/api/v1/config/probe-llm"),
        ("GET", "/api/v1/projects"),
        ("POST", "/api/v1/projects"),
        ("GET", "/api/v1/projects/{project_id}"),
        ("PATCH", "/api/v1/projects/{project_id}"),
        ("DELETE", "/api/v1/projects/{project_id}"),
        ("GET", "/api/v1/projects/{project_id}/dossier"),
        ("GET", "/api/v1/projects/{project_id}/spec"),
        ("POST", "/api/v1/projects/{project_id}/spec"),
        ("GET", "/api/v1/projects/{project_id}/progress-log"),
        ("GET", "/api/v1/projects/{project_id}/audit"),
        ("GET", "/api/v1/projects/{project_id}/pareto"),
        ("GET", "/api/v1/projects/{project_id}/chat"),
        ("POST", "/api/v1/projects/{project_id}/chat"),
        ("POST", "/api/v1/projects/{project_id}/run"),
        ("POST", "/api/v1/projects/{project_id}/resume"),
        ("POST", "/api/v1/projects/{project_id}/revisions"),
        ("POST", "/api/v1/projects/{project_id}/cancel"),
        ("GET", "/api/v1/projects/{project_id}/stream"),
        ("POST", "/api/v1/projects/{project_id}/simulate"),
        ("POST", "/api/v1/planner/plan"),
        ("GET", "/api/v1/planner/usage"),
        ("GET", "/api/v1/projects/{project_id}/export/bundle.zip"),
        ("GET", "/api/v1/projects/{project_id}/export/sim.zip"),
        ("GET", "/api/v1/trash"),
        ("POST", "/api/v1/trash/{name}/restore"),
        ("POST", "/api/v1/trash/purge"),
        ("GET", "/"),
        ("GET", "/static/{asset_path:path}"),
    }
    actual = set()
    for r in app.routes:
        methods = getattr(r, "methods", None)
        path = getattr(r, "path", None)
        if methods and path:
            for m in methods:
                if m in ("GET", "POST", "PATCH", "DELETE", "PUT"):
                    actual.add((m, path))
    assert actual == expected, f"extra={actual - expected}, missing={expected - actual}"
    assert len(actual) == 32
