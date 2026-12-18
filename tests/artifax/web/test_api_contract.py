"""API contract tests: health, config blockers, capabilities, projects CRUD, ETag, audit, chat, idempotency."""
from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from artifax_agent.web.config import WebConfig
from artifax_agent.web.server import create_app


def test_openapi_disabled_by_default(client: TestClient) -> None:
    assert client.get("/openapi.json").status_code == 404
    assert client.get("/docs").status_code == 404
    assert client.get("/redoc").status_code == 404


def test_health_and_capabilities_and_index_headers(client: TestClient) -> None:
    r = client.get("/api/v1/health")
    assert r.status_code == 200
    assert "X-Request-Id" in r.headers
    body = r.json()
    assert body["status"] == "ok"
    assert body["runner"] == "thread"

    cap = client.get("/api/v1/capabilities")
    assert cap.status_code == 200
    cdata = cap.json()
    assert "sin" in cdata["functions"]
    assert cdata["export_langs"] == ["rust", "python", "cpp20"]
    assert len(cdata["physics_profiles"]) == 3

    idx = client.get("/")
    assert idx.status_code == 200
    assert "Content-Security-Policy" in idx.headers
    assert "unsafe-inline" not in idx.headers["Content-Security-Policy"]
    assert idx.headers["X-Content-Type-Options"] == "nosniff"


def test_config_blockers_when_unpriced_or_missing_provider(tmp_path: Path) -> None:
    cfg = WebConfig(
        projects_dir=tmp_path / "p",
        provider=None,
        pricing={},
        runner="thread",
    )
    app = create_app(cfg)
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        r = c.get("/api/v1/config")
        assert r.status_code == 200
        codes = {b["code"] for b in r.json()["blockers"]}
        assert "NO_PROVIDER" in codes


def test_projects_crud_trash_restore_and_idempotency(client: TestClient) -> None:
    headers = {"Idempotency-Key": "create-key-1"}
    r1 = client.post("/api/v1/projects", json={"display_name": "Wing Spar"}, headers=headers)
    assert r1.status_code == 201
    r2 = client.post("/api/v1/projects", json={"display_name": "Wing Spar"}, headers=headers)
    assert r2.status_code == 201
    assert r1.json()["project_id"] == r2.json()["project_id"]

    pid = r1.json()["project_id"]
    lst = client.get("/api/v1/projects")
    assert lst.status_code == 200
    assert any(p["project_id"] == pid for p in lst.json()["projects"])

    patched = client.patch(f"/api/v1/projects/{pid}", json={"display_name": "Wing Spar v2", "pinned": True})
    assert patched.status_code == 200
    assert patched.json()["display_name"] == "Wing Spar v2"
    assert patched.json()["pinned"] is True

    # Delete confirm mismatch -> 400
    bad_del = client.delete(f"/api/v1/projects/{pid}?confirm=wrong")
    assert bad_del.status_code == 400
    assert bad_del.json()["detail"]["code"] == "CONFIRM_MISMATCH"

    # Soft delete -> trash -> restore
    ok_del = client.delete(f"/api/v1/projects/{pid}?confirm={pid}")
    assert ok_del.status_code == 200
    trashed_as = ok_del.json()["trashed_as"]

    tr = client.get("/api/v1/trash")
    assert tr.status_code == 200
    assert any(i["name"] == trashed_as for i in tr.json()["items"])

    rest = client.post(f"/api/v1/trash/{trashed_as}/restore")
    assert rest.status_code == 200
    assert rest.json()["restored_project_id"] == pid


def test_dossier_etag_audit_pareto_chat_and_extra_forbid(client: TestClient, certified_project: str) -> None:
    d1 = client.get(f"/api/v1/projects/{certified_project}/dossier")
    assert d1.status_code == 200
    etag = d1.headers["etag"]
    d2 = client.get(f"/api/v1/projects/{certified_project}/dossier", headers={"If-None-Match": etag})
    assert d2.status_code == 304

    au = client.get(f"/api/v1/projects/{certified_project}/audit")
    assert au.status_code == 200
    assert au.json()["ok"] is True

    par = client.get(f"/api/v1/projects/{certified_project}/pareto")
    assert par.status_code == 200
    assert par.json()["has_model"] is True

    ch_post = client.post(f"/api/v1/projects/{certified_project}/chat", json={"text": "/status"})
    assert ch_post.status_code == 201
    ch_get = client.get(f"/api/v1/projects/{certified_project}/chat")
    assert ch_get.status_code == 200
    assert len(ch_get.json()["entries"]) == 1

    # extra="forbid" rejects unknown fields
    bad = client.post("/api/v1/projects", json={"display_name": "X", "unknown_field": 123})
    assert bad.status_code == 422
