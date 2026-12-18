"""Layering and re-export invariants for artifax_agent.service and artifax_agent.web."""
from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SERVICE_DIR = REPO_ROOT / "artifax_agent" / "service"
WEB_DIR = REPO_ROOT / "artifax_agent" / "web"
HYPO_DIR = REPO_ROOT / "hypo_verify"


def _imported_names(py_file: Path) -> list[tuple[str, int]]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    found: list[tuple[str, int]] = []
    parts = list(py_file.relative_to(REPO_ROOT).with_suffix("").parts)
    pkg = parts if py_file.name == "__init__.py" else parts[:-1]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                found.append((a.name, node.lineno))
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base_parts = pkg[: len(pkg) - (node.level - 1)]
                base = ".".join(base_parts + ([node.module] if node.module else []))
            else:
                base = node.module or ""
            found.append((base, node.lineno))
            for a in node.names:
                if a.name != "*":
                    found.append((f"{base}.{a.name}", node.lineno))
    return found


def test_service_never_imports_cli_web_or_http_frameworks() -> None:
    forbidden = ("artifax_agent.cli", "artifax_agent.web", "fastapi", "starlette", "uvicorn")
    bad = []
    for p in sorted(SERVICE_DIR.rglob("*.py")):
        for imp, line in _imported_names(p):
            if any(imp == f or imp.startswith(f + ".") for f in forbidden):
                bad.append(f"{p.relative_to(REPO_ROOT)}:{line} imports {imp}")
    assert not bad, "\n".join(bad)


def test_web_never_imports_cli() -> None:
    bad = []
    for p in sorted(WEB_DIR.rglob("*.py")):
        for imp, line in _imported_names(p):
            if imp == "artifax_agent.cli" or imp.startswith("artifax_agent.cli."):
                bad.append(f"{p.relative_to(REPO_ROOT)}:{line} imports {imp}")
    assert not bad, "\n".join(bad)


def test_web_init_never_imports_fastapi_at_import_time() -> None:
    code = (
        "import sys, artifax_agent.web; "
        "bad = [m for m in sys.modules if m in ('fastapi', 'uvicorn', 'starlette')]; "
        "assert not bad, f'web/__init__ eagerly loaded {bad}'"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False, cwd=REPO_ROOT)
    assert proc.returncode == 0, proc.stderr


def test_hypo_verify_never_imports_web_or_service() -> None:
    bad = []
    for p in sorted(HYPO_DIR.rglob("*.py")):
        for imp, line in _imported_names(p):
            if imp.startswith(("artifax_agent.web", "artifax_agent.service")):
                bad.append(f"{p.relative_to(REPO_ROOT)}:{line} imports {imp}")
    assert not bad, "\n".join(bad)


def test_cli_backwards_compatible_reexports() -> None:
    from artifax_agent import cli

    for name in (
        "draft_to_task_spec",
        "cmd_resume",
        "audit_workspace",
        "main",
        "build_parser",
        "_RunLock",
        "_assemble",
        "_load_pricing",
    ):
        assert hasattr(cli, name), f"artifax_agent.cli missing re-export {name}"
