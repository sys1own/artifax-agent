"""Web API contract for GET/POST /api/v1/projects/{id}/spec: read-only GET, metered POST on the daily Flash governor,
auth/CSRF gates, run-busy handling, bundle inclusion. Zero live tokens."""
from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hypo_verify.config import Tier

from artifax_agent.docs_writer.spec_context import build_spec_evidence_packet
from artifax_agent.docs_writer.tech_spec import TECH_SPEC, TECH_SPEC_META, render_fallback_body
from artifax_agent.service import ART
from artifax_agent.service.readonly import audit_workspace
from artifax_agent.web.config import WebConfig
from artifax_agent.web.server import create_app
from tests.artifax.test_tech_spec import CARGO_TARGET, seed_consistent

from .conftest import PRICING_FIXTURE


class _SpecFlash:
    def __init__(self, ws: Path, *, tier: Tier, model: str, budget_hook: Any) -> None:
        self.ws, self.tier, self.model, self.hook = ws, tier, model, budget_hook
        self.api_key = "dummy"

    def generate(self, messages: list[dict[str, str]], **_kw: Any) -> str:
        rid = self.hook.reserve(scope="OUTER_AGENT", cycle_id=0, model_id=self.model, prompt_tokens_est=3000,
                                max_output_tokens=2000)
        text = render_fallback_body(build_spec_evidence_packet(self.ws, cargo_target_dir=CARGO_TARGET))
        self.hook.reconcile(rid, actual_input_tokens=2800, actual_output_tokens=1500, status="COMMITTED")
        return text


def _cfg(tmp_path: Path, **kw: Any) -> WebConfig:
    base: dict[str, Any] = dict(projects_dir=tmp_path / "projects", provider="test", reasoning_model="fake-pro",
                                fast_model="fake-flash", pricing=PRICING_FIXTURE, runner="thread",
                                max_concurrent_runs=2, planner_max_cost_usd=0.50, token=None,
                                cargo_target_dir=CARGO_TARGET)
    base.update(kw)
    return WebConfig(**base)


def _app(cfg: WebConfig, pid: str):
    ws = seed_consistent(cfg.projects_dir / pid)

    def factory(*, provider: str, model: str, tier: Tier, budget_hook: Any) -> _SpecFlash:
        return _SpecFlash(ws, tier=tier, model=model, budget_hook=budget_hook)

    app = create_app(cfg, planner_client_factory=factory)
    app.state.rate_limits_enabled = False
    return app, ws


PID = "cryo-wall-a1b2"


def test_get_post_spec_roundtrip_metered_on_daily_governor(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    app, ws = _app(cfg, PID)
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        r0 = c.get(f"/api/v1/projects/{PID}/spec")
        assert r0.status_code == 200
        assert r0.json()["exists"] is False and r0.json()["markdown"] in ("", None)
        assert r0.headers["cache-control"] == "no-store"
        assert not (ws / TECH_SPEC).exists()  # GET never generates

        r1 = c.post(f"/api/v1/projects/{PID}/spec", json={})
        assert r1.status_code == 200, r1.text
        b = r1.json()
        assert b["exists"] is True and b["stale"] is False
        assert b["meta"]["source"] == "flash_llm" and b["meta"]["grounding_ok"] is True
        assert b["day_spent_usd"] > 0 and b["day_cap_usd"] == pytest.approx(0.50)
        assert b["markdown"].startswith("# ") and "DESIGN_DOSSIER.md" in b["markdown"]

        r2 = c.get(f"/api/v1/projects/{PID}/spec")
        assert r2.json()["exists"] is True and r2.json()["markdown"] == b["markdown"]
        assert r2.json()["meta"]["tech_spec_blake3"] == b["meta"]["tech_spec_blake3"]

        # not forced + current -> no second spend
        spent = b["day_spent_usd"]
        r3 = c.post(f"/api/v1/projects/{PID}/spec", json={"force": False})
        assert r3.status_code == 200 and r3.json()["meta"]["tech_spec_blake3"] == b["meta"]["tech_spec_blake3"]
        r4 = c.post(f"/api/v1/projects/{PID}/spec", json={"force": True})
        assert r4.status_code == 200 and r4.json()["day_spent_usd"] > spent

    # planner governor ledger lives under the private web dir, never in the workspace ledger
    assert list((cfg.projects_dir / ".artifax-web" / "planner").glob("*/"))
    assert audit_workspace(ws)["passed"] is True
    events = [json.loads(x) for x in (ws / ART / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [e["phase"] for e in events if e.get("kind") == "TECH_SPEC_PROGRESS"][:2] == ["start", "ready"]


def test_post_spec_daily_cap_degrades_to_deterministic_summary(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, planner_max_cost_usd=0.0000001)
    app, ws = _app(cfg, PID)
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        r = c.post(f"/api/v1/projects/{PID}/spec", json={})
        assert r.status_code == 200, r.text
        assert r.json()["meta"]["source"] == "deterministic_fallback"
        assert r.json()["meta"]["grounding_ok"] is True
    assert audit_workspace(ws)["passed"] is True


def test_spec_routes_enforce_token_origin_and_content_type(tmp_path: Path) -> None:
    token = "tok_" + "b" * 32
    cfg = _cfg(tmp_path, token=token)
    app, _ws = _app(cfg, PID)
    auth = {"Authorization": f"Bearer {token}"}
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        assert c.get(f"/api/v1/projects/{PID}/spec").status_code == 401
        assert c.post(f"/api/v1/projects/{PID}/spec", json={}).status_code == 401
        assert c.get(f"/api/v1/projects/{PID}/spec", headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert c.get(f"/api/v1/projects/{PID}/spec", headers=auth).status_code == 200
        ok = c.post(f"/api/v1/projects/{PID}/spec", json={}, headers=auth)
        assert ok.status_code == 200, ok.text
        # CSRF: cross-origin and non-JSON POSTs are rejected even with a valid token
        bad_origin = c.post(f"/api/v1/projects/{PID}/spec", json={}, headers={**auth, "Origin": "http://evil.example"})
        assert bad_origin.status_code in (400, 403)
        bad_ct = c.post(f"/api/v1/projects/{PID}/spec", content="{}", headers={**auth, "Content-Type": "text/plain"})
        assert bad_ct.status_code in (400, 415)


def test_spec_rejects_bad_project_ids_and_unknown_projects(client: TestClient) -> None:
    assert client.get("/api/v1/projects/BAD_UPPER/spec").status_code in (400, 404, 422)
    assert client.get("/api/v1/projects/nope-0000/spec").status_code == 404
    assert client.post("/api/v1/projects/nope-0000/spec", json={}).status_code == 404


def test_spec_post_busy_while_run_is_active(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    app, _ws = _app(cfg, PID)
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        app.state.run_manager.is_running = lambda _pid: True  # type: ignore[method-assign]
        r = c.post(f"/api/v1/projects/{PID}/spec", json={})
        assert r.status_code == 409 and r.json()["detail"]["code"] == "PROJECT_BUSY"


def test_bundle_zip_ships_spec_and_sidecar_after_generation(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    app, _ws = _app(cfg, PID)
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        b0 = c.get(f"/api/v1/projects/{PID}/export/bundle.zip")
        assert b0.status_code == 200
        z0 = tmp_path / "b0.zip"
        z0.write_bytes(b0.content)
        with zipfile.ZipFile(z0) as zf:
            assert TECH_SPEC not in zf.namelist()  # absent until generated
        assert c.post(f"/api/v1/projects/{PID}/spec", json={}).status_code == 200
        b1 = c.get(f"/api/v1/projects/{PID}/export/bundle.zip")
        assert b1.status_code == 200
        z1 = tmp_path / "b1.zip"
        z1.write_bytes(b1.content)
        with zipfile.ZipFile(z1) as zf:
            names = set(zf.namelist())
            assert TECH_SPEC in names and f"{ART}/{TECH_SPEC_META}" in names
            assert "# " in zf.read(TECH_SPEC).decode("utf-8")
