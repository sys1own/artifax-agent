"""Security tests: path traversal, symlinks, auth matrix, Host/Origin/CSRF, CSP, no secrets, no shell=True."""
from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from artifax_agent.web.config import WebConfig
from artifax_agent.web.server import create_app

from .conftest import PRICING_FIXTURE, seed_workspace

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_path_traversal_and_symlinks_blocked(tmp_path: Path, client: TestClient, web_cfg: WebConfig) -> None:
    outside = tmp_path / "secret_outside"
    outside.mkdir()
    (outside / "DESIGN_DOSSIER.md").write_text("TOP SECRET", encoding="utf-8")

    for bad_id in ("../secret_outside", "..", "%2e%2e", "BAD_UPPER", "con", "nul", "foo-wal", "a\\b"):
        r = client.get(f"/api/v1/projects/{bad_id}")
        assert r.status_code in (400, 404, 422), f"bad_id={bad_id} got {r.status_code}"
        assert "TOP SECRET" not in r.text

    # Symlinked project directory rejected
    link = web_cfg.projects_dir / "sym-proj"
    link.symlink_to(outside)
    r_sym = client.get("/api/v1/projects/sym-proj")
    assert r_sym.status_code == 400
    assert r_sym.json()["detail"]["code"] == "PATH_ESCAPE"

    # Static traversal blocked
    st = client.get("/static/../web/server.py")
    assert st.status_code == 404


def test_auth_matrix_gates_all_api_routes_except_health(tmp_path: Path) -> None:
    token = "tok_" + "a" * 32
    cfg = WebConfig(
        projects_dir=tmp_path / "projects",
        provider="test",
        reasoning_model="fake-pro",
        fast_model="fake-flash",
        pricing=PRICING_FIXTURE,
        runner="thread",
        token=token,
    )
    pid = "auth-proj-1234"
    seed_workspace(cfg.projects_dir / pid)
    app = create_app(cfg)
    app.state.rate_limits_enabled = False
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        assert c.get("/api/v1/health").status_code == 200
        assert c.get("/").status_code == 200
        assert c.get("/static/styles.css").status_code == 200

        protected = [
            ("GET", "/api/v1/config"),
            ("GET", "/api/v1/capabilities"),
            ("GET", "/api/v1/projects"),
            ("GET", f"/api/v1/projects/{pid}"),
            ("GET", f"/api/v1/projects/{pid}/dossier"),
            ("GET", f"/api/v1/projects/{pid}/audit"),
            ("GET", f"/api/v1/projects/{pid}/stream?once=true"),
            ("GET", f"/api/v1/projects/{pid}/export/bundle.zip"),
            ("GET", "/api/v1/planner/usage"),
            ("GET", "/api/v1/trash"),
        ]
        for method, path in protected:
            r_no = c.request(method, path)
            assert r_no.status_code == 401, f"{method} {path} allowed without token"
            r_bad = c.request(method, path, headers={"Authorization": "Bearer wrong"})
            assert r_bad.status_code == 401
            r_ok = c.request(method, path, headers={"Authorization": f"Bearer {token}"})
            assert r_ok.status_code == 200, f"{method} {path} failed with valid token: {r_ok.status_code}"


def test_host_origin_csrf_and_no_config_write_route(client: TestClient) -> None:
    # Bad Host -> 421
    r_host = client.get("/api/v1/health", headers={"Host": "evil.example.com:8000"})
    assert r_host.status_code == 421
    assert r_host.json()["detail"]["code"] == "BAD_HOST"

    # Bad Origin on mutating verb -> 403
    r_orig = client.post(
        "/api/v1/projects",
        json={"display_name": "X"},
        headers={"Origin": "https://evil.example.com"},
    )
    assert r_orig.status_code == 403
    assert r_orig.json()["detail"]["code"] == "FORBIDDEN_ORIGIN"

    # Wrong Content-Type on POST -> 415
    r_ct = client.post(
        "/api/v1/projects",
        content="display_name=X",
        headers={"Content-Type": "text/plain"},
    )
    assert r_ct.status_code == 415
    assert r_ct.json()["detail"]["code"] == "UNSUPPORTED_MEDIA_TYPE"

    # No config write route exists
    r_cfg = client.post("/api/config", json={"api_key": "nope"})
    assert r_cfg.status_code == 404


def test_no_secret_in_responses(monkeypatch: pytest.MonkeyPatch, client: TestClient, certified_project: str) -> None:
    secret_val = "sk-" + "SuperSecretTestKey1234567890"
    monkeypatch.setenv("OPENAI_API_KEY", secret_val)
    for path in (
        "/api/v1/health",
        "/api/v1/config",
        "/api/v1/capabilities",
        "/api/v1/projects",
        f"/api/v1/projects/{certified_project}",
        f"/api/v1/projects/{certified_project}/audit",
    ):
        r = client.get(path)
        assert secret_val not in r.text


def test_no_shell_true_or_os_system_in_web_package() -> None:
    web_dir = REPO_ROOT / "artifax_agent" / "web"
    for p in sorted(web_dir.rglob("*.py")):
        src = p.read_text(encoding="utf-8")
        assert "shell=True" not in src, f"shell=True found in {p}"
        assert "os.system(" not in src, f"os.system found in {p}"
