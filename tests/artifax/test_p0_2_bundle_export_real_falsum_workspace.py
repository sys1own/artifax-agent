"""v1.2 P0-2 regression: a workspace produced by a REAL embedded-Falsum campaign carries no absolute host path in its
durable state, so `GET /export/bundle.zip` returns 200, round-trips through `artifax audit`, and the workspace stays valid
after being moved (audit v1 blocked every bundle with a 409 because `vault_dir` was persisted as an absolute path)."""
from __future__ import annotations

import json
import shutil
import sqlite3
import zipfile
from pathlib import Path

import pytest

from artifax_agent import cli
from artifax_agent.service.readonly import audit_workspace
from tests.artifax.campaign import setup_campaign
from tests.artifax.test_minimize_convergence_and_bounds import DRAFT, DTOT, PTOT, _p

pytestmark = [pytest.mark.cargo, pytest.mark.xdist_group(name="e2e_minimize")]

fastapi = pytest.importorskip("fastapi")


def _host_markers(ws: Path, tmp_root: Path) -> list[str]:
    return sorted({str(ws), str(tmp_root), "/home/", "/Users/", "C:\\Users\\"})


def _sqlite_text(db_path: Path) -> str:
    con = sqlite3.connect(str(db_path))
    try:
        return "\n".join(line for line in con.iterdump())
    finally:
        con.close()


def test_real_falsum_workspace_is_host_path_free_exports_bundle_and_audits(tmp_path, monkeypatch, capsys, sim_target_dir):
    from fastapi.testclient import TestClient

    from artifax_agent.web.config import WebConfig
    from artifax_agent.web.server import create_app
    from tests.artifax.web.conftest import PRICING_FIXTURE

    script = [_p("heat_leak", "wall_p_tot", PTOT), _p("thickness", "wall_d_tot", DTOT),
              _p("heat_leak", "p_tot_floor", None, "CERTIFY_PHYSICAL_UPPER_BOUND", "B5:")]
    work = tmp_path / "work"
    work.mkdir()
    ws, _llm, _ = setup_campaign(work, monkeypatch, script, DRAFT)
    code = cli.main(["run", "-w", str(ws), "--goal", "Minimise the heat leak of a two-layer cryogenic wall within 85 mm.",
                     "--max-cycles", "6", "--max-cost-usd", "0.50", "--cargo-target-dir", str(sim_target_dir)])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["verdict"] == "PARETO_CONVERGED_CERTIFIED", out
    assert (ws / ".artifax" / "falsum").is_dir(), "the campaign must have run real Falsum (vault under .artifax/falsum)"

    # 1. zero absolute host paths in SQLite state and in every text file the workspace persists
    markers = _host_markers(ws, tmp_path)
    dump = _sqlite_text(ws / ".artifax" / "workspace_state.sqlite")
    assert "vault_dir" in dump, "the portable envelope must still record where the vault is (relative)"
    for m in markers:
        assert m not in dump, f"absolute host path {m!r} persisted in SQLite state"
    for f in (ws / ".artifax").glob("*.jsonl"):
        txt = f.read_text(encoding="utf-8", errors="replace")
        for m in markers:
            assert m not in txt, f"absolute host path {m!r} persisted in {f.name}"

    # 2. the sealed run still audits where it was produced
    assert audit_workspace(ws)["passed"] is True

    # 3. the project is exportable as a bundle (200), and the bundle restores + audits (exit 0)
    projects = tmp_path / "projects"
    projects.mkdir()
    pid = "cryo-wall-f1f1"
    shutil.move(str(ws), str(projects / pid))   # relocation must not matter: nothing absolute is persisted
    cfg = WebConfig(projects_dir=projects, host="127.0.0.1", port=8000, provider="test", reasoning_model="fake-pro",
                    fast_model="fake-flash", pricing=PRICING_FIXTURE, runner="thread", max_concurrent_runs=1,
                    planner_max_cost_usd=0.5, token=None)
    app = create_app(cfg)
    app.state.rate_limits_enabled = False
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        rb = client.get(f"/api/v1/projects/{pid}/export/bundle.zip")
    assert rb.status_code == 200, rb.text[:300]
    bzip = tmp_path / "bundle.zip"
    bzip.write_bytes(rb.content)
    restore = tmp_path / "restored"
    with zipfile.ZipFile(bzip) as zf:
        zf.extractall(restore)
    shutil.copy2(restore / ".artifax" / "state" / "workspace_state.snapshot.sqlite",
                 restore / ".artifax" / "workspace_state.sqlite")
    rep = audit_workspace(restore)
    assert rep["passed"] is True, {k: v for k, v in rep["checks"].items() if v is not True}
    assert cli.main(["audit", "-w", str(restore)]) == 0
    capsys.readouterr()


def test_portable_envelope_rewrites_absolute_vault_dir_to_workspace_relative(tmp_path):
    from types import SimpleNamespace

    from artifax_agent.control.fsm import ArtifaxFSM

    ws = tmp_path / "w"
    (ws / ".artifax" / "falsum" / ".hypo" / "research_vault" / "r1").mkdir(parents=True)
    abs_vault = str(ws / ".artifax" / "falsum" / ".hypo" / "research_vault" / "r1")

    class _Env:
        vault_run_id = "r1"

        def model_dump(self, mode="json"):
            return {"vault_dir": abs_vault, "vault_run_id": "r1"}

    fake = SimpleNamespace(ws=ws)
    rel = ArtifaxFSM._portable_envelope(fake, _Env())
    assert rel["vault_dir"] == ".artifax/falsum/.hypo/research_vault/r1"
    assert str(tmp_path) not in json.dumps(rel)

    outside = SimpleNamespace(ws=ws)

    class _Env2(_Env):
        def model_dump(self, mode="json"):
            return {"vault_dir": "/elsewhere/vault/r1", "vault_run_id": "r1"}

    assert ArtifaxFSM._portable_envelope(outside, _Env2())["vault_dir"] == ".artifax/falsum/.hypo/research_vault/r1"
