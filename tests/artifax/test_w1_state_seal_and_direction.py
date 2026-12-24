"""Run state, verdict and Pareto rows are sealed; comparators and shadow-price directions are exact (zero LLM)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from artifax_agent.docs_writer.spec_context import _kkt_marginals, _sanitize_text, is_binding
from artifax_agent.docs_writer.tech_spec import _driver_statements
from artifax_agent.service import ART, DB_NAME
from artifax_agent.service.lifecycle import verify_resume_integrity
from artifax_agent.service.readonly import audit_workspace, latest_run, open_db, pareto_doc
from artifax_agent.storage.run_manifest import build_manifest, read_manifest, verify_manifest_seal, write_manifest
from artifax_agent.storage.state_db import StateDB
from artifax_agent.schemas.errors import IntegrityError
from tests.artifax.web.conftest import seed_workspace

_TAMPERS = {
    "verdict": ("UPDATE runs SET terminal_verdict='PARETO_CONVERGED_CERTIFIED'", "VERDICT_TAMPERED"),
    "state": ("UPDATE runs SET fsm_state='PARETO_CONVERGED_CERTIFIED'", "STATE_TAMPERED"),
    "pareto": ("UPDATE pareto_frontier SET objectives_json=replace(objectives_json,'60.0','30.0')", "PARETO_TAMPERED"),
}


def _sql(ws: Path, statement: str) -> None:
    db = StateDB(ws / ART / DB_NAME, read_only=False)
    try:
        with db.begin_immediate() as cur:
            cur.execute(statement)
        db.checkpoint()
    finally:
        db.close()


def test_sealed_workspace_audits_clean(tmp_path: Path) -> None:
    rep = audit_workspace(seed_workspace(tmp_path / "w"))
    assert rep["passed"], rep["checks"]
    assert rep["pareto_front_sealed"] is True and rep["integrity_codes"] == [] and rep["warnings"] == []
    assert rep["checks"]["pareto_front_0x16"] and rep["checks"]["terminal_verdict_0x16"]


@pytest.mark.parametrize("kind", sorted(_TAMPERS))
def test_edited_sqlite_fails_audit_and_resume(tmp_path: Path, kind: str) -> None:
    ws = seed_workspace(tmp_path / "w")
    statement, code = _TAMPERS[kind]
    _sql(ws, statement)
    rep = audit_workspace(ws)
    assert not rep["passed"] and code in rep["integrity_codes"], rep["checks"]
    assert pareto_doc(ws)["audit_failed"] is True
    db = open_db(ws, read_only=True)
    try:
        with pytest.raises(IntegrityError) as err:
            verify_resume_integrity(ws, db, latest_run(db))
    finally:
        db.close()
    assert err.value.code == code


def test_manifest_without_front_digest_stays_readable_and_says_unsealed(tmp_path: Path) -> None:
    ws = seed_workspace(tmp_path / "w")
    path = ws / ART / "run_manifest.json"
    old = read_manifest(path)
    fields = {k: v for k, v in old.items() if k not in ("manifest_blake3", "pareto_digest", "schema_version")}
    legacy = build_manifest(**fields)
    assert "pareto_digest" not in legacy and verify_manifest_seal(legacy)
    write_manifest(path, legacy)
    rep = audit_workspace(ws)
    assert rep["passed"], rep["checks"]
    assert rep["pareto_front_sealed"] is False and "UNSEALED" in rep["warnings"][0]


def test_comparators_survive_sanitising_but_markup_does_not() -> None:
    raw = "> quoted\nKeep t/R >= 0.025, T <= 380 K and x > 1.\n>= 5 stays\n<script>alert(1)</script> <!-- c -->"
    out = _sanitize_text(raw, 500)
    assert "t/R >= 0.025" in out and "T <= 380 K" in out and "x > 1" in out and ">= 5 stays" in out
    assert out.startswith("quoted") and "<script" not in out and "</script" not in out and "<!--" not in out


class _C:
    def __init__(self, cid: str, comparator: str) -> None:
        self.constraint_id, self.comparator = cid, comparator


class _O:
    def __init__(self, direction: str) -> None:
        self.objective_id, self.direction = "f", direction


class _Task:
    def __init__(self, direction: str, comparator: str) -> None:
        self.objectives, self.constraints = (_O(direction),), (_C("c", comparator),)


@pytest.mark.parametrize("direction", ["MINIMIZE", "MAXIMIZE"])
@pytest.mark.parametrize("comparator", ["<=", ">="])
def test_shadow_price_direction_matches_finite_differences(direction: str, comparator: str) -> None:
    """f = 3x with one active limit x ~ b: whichever side binds, loosening moves the optimum the improving way."""
    b, slope = 2.0, 3.0
    # choose the sign of f so that the limit is the thing that stops the optimiser
    k = slope if (direction, comparator) in (("MINIMIZE", ">="), ("MAXIMIZE", "<=")) else -slope
    base = {"design": {"x": b}, "objectives": {"f": k * b}, "bound_status": {"x": "INTERIOR"}, "constraints": [
        {"id": "c", "comparator": comparator, "limit": b, "binding": True}]}
    out = _kkt_marginals(_Task(direction, comparator), base, {"x": b}, {"f": k * b}, {"f": {"x": 1.0}},
                         {"c": {"x": 1.0}}, {"x": type("D", (), {"name": "x", "lo": 0.0, "hi": 9.0})()})
    assert out is not None
    row = out["constraint_limit_shadow_prices"][0]
    loosened = b + 1e-6 if comparator == "<=" else b - 1e-6
    finite_difference = (k * loosened - k * b) / 1e-6
    assert row["objective_change_per_unit_loosening"] == pytest.approx(finite_difference, rel=1e-4)
    assert row["d_objective_d_limit"] == pytest.approx(k, rel=1e-6)
    packet = type("P", (), {"sensitivities": {"active_set_marginals": out}, "baseline": {}, "constraints": [], "certified_box": {},
                          "design_variables": []})()
    text = "\n".join(_driver_statements(packet))
    assert ("lowering the limit" if comparator == ">=" else "raising the limit") in text


@pytest.mark.parametrize("limit", [0.025, 1.0, 2.0e7])
def test_binding_is_scale_relative(limit: float) -> None:
    assert is_binding(5e-4 * limit, limit)
    assert not is_binding(0.01 * limit, limit)
    assert not is_binding(0.69 * limit, limit)
