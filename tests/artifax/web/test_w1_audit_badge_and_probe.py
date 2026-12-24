"""Web views never present tampered results as certified; `/probe` names violated constraints (zero LLM)."""
from __future__ import annotations

import pytest

from tests.artifax.test_w1_state_seal_and_direction import _TAMPERS, _sql
from tests.artifax.web.conftest import seed_workspace


@pytest.mark.parametrize("kind", sorted(_TAMPERS))
def test_web_never_presents_tampered_results_as_certified(client, web_cfg, kind: str) -> None:
    pid = "cryo-wall-a1b2"
    ws = seed_workspace(web_cfg.projects_dir / pid)
    assert client.get(f"/api/v1/projects/{pid}").json()["audit_failed"] is False
    _sql(ws, _TAMPERS[kind][0])
    detail = client.get(f"/api/v1/projects/{pid}").json()
    assert detail["audit_failed"] is True and detail["status"] == "HALTED_INTEGRITY" and detail["verdict"] is None
    assert client.get(f"/api/v1/projects/{pid}/pareto").json()["audit_failed"] is True
    assert client.get(f"/api/v1/projects/{pid}/audit").json()["ok"] is False
