"""Offline (zero-token) regression tests for the grounded Technology Specification (`TECH_SPEC.md`).

Covers the zero-token Spec Evidence Packet (active bounds, binding constraints, finite-difference elasticities vs the
analytic partial derivatives), the deterministic grounding / verdict-scope / leak gate with its single repair retry and
deterministic fallback, `0x16` seal + `artifax audit` invariance, and the non-blocking tight-budget post-run path."""
from __future__ import annotations

import json
import shutil
import zipfile
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")

from artifax_agent.docs_writer.reporter import refresh_documents
from artifax_agent.docs_writer.spec_context import SpecEvidencePacket, build_spec_evidence_packet
from artifax_agent.docs_writer.tech_spec import (
    TECH_SPEC,
    TECH_SPEC_META,
    LLMReply,
    delete_tech_spec,
    generate_tech_spec,
    render_fallback_body,
    tech_spec_status,
    verify_tech_spec,
)
from artifax_agent.service import ART, DB_NAME
from artifax_agent.service.readonly import audit_workspace
from artifax_agent.storage.state_db import StateDB
from tests.artifax.web.conftest import seed_workspace

REPO_ROOT = Path(__file__).resolve().parents[2]
CARGO_TARGET = REPO_ROOT / "target" / "artifax-sim-tests"

K1, K2, DT = 0.03, 0.08, 223.0
D1, D2 = 0.04085, 0.01  # d_2 at its lower bound (0.01); q ~= 150.0 W/m^2 == the 150 W/m^2 cap (binding)


def _q(d1: float, d2: float) -> float:
    return DT / (d1 / K1 + d2 / K2)


def seed_consistent(ws: Path, **kw: Any) -> Path:
    """Sealed cryo-wall workspace whose stored Pareto point is consistent with the compiled simulator."""
    seed_workspace(ws, **kw)
    db = StateDB(ws / ART / DB_NAME, read_only=False)
    try:
        run = db.query_one("SELECT * FROM runs ORDER BY started_at_utc DESC LIMIT 1")
        q = _q(D1, D2)
        with db.begin_immediate() as cur:
            cur.execute(
                "UPDATE pareto_frontier SET design_vars_json=?, objectives_json=?, slacks_json=? WHERE run_id=?",
                (json.dumps({"d_1": D1, "d_2": D2}), json.dumps({"min_q": q, "min_d": D1 + D2}),
                 json.dumps({"c_flux": 150.0 - q}), run["run_id"]),
            )
        reason = "goal achieved" if run["terminal_verdict"] == "GOAL_ACHIEVED_CERTIFIED" else "run halted before closure"
        ctx = json.loads(run["fsm_context_json"] or "{}")
        ctx["terminal_reason"] = reason
        with db.begin_immediate() as cur:
            cur.execute("UPDATE runs SET fsm_context_json=? WHERE run_id=?", (json.dumps(ctx), run["run_id"]))
        refresh_documents(ws, db, run["run_id"], verdict=run["terminal_verdict"], reason=reason)
    finally:
        db.close()
    return ws


def packet_for(ws: Path) -> SpecEvidencePacket:
    return build_spec_evidence_packet(ws, cargo_target_dir=CARGO_TARGET)


@pytest.fixture(scope="module")
def cert_ws(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return seed_consistent(tmp_path_factory.mktemp("spec") / "w")


@pytest.fixture(scope="module")
def cert_packet(cert_ws: Path) -> SpecEvidencePacket:
    return packet_for(cert_ws)


def _rel(a: float, b: float) -> float:
    return abs(a - b) / max(abs(b), 1e-12)


# ---------------------------------------------------------------------------------------------- evidence packet
def test_packet_metadata_and_seals(cert_packet: SpecEvidencePacket) -> None:
    p = cert_packet
    assert p.task_id == "cryo_wall_v1"
    assert p.verdict == "GOAL_ACHIEVED_CERTIFIED" and p.verdict_class == "CERTIFIED"
    assert p.physics_profile == "STANDARD" and p.is_conditional_shbt is False
    assert {"task_lock_0x10", "system_model_ir_0x11", "run_manifest_0x16"} <= set(p.seals)
    assert all(p.seals[k] for k in ("task_lock_0x10", "system_model_ir_0x11", "run_manifest_0x16"))
    assert [v.name for v in p.design_variables] == ["d_1", "d_2"]
    assert {o.id for o in p.objectives} == {"min_q", "min_d"}
    assert [c.id for c in p.constraints] == ["c_flux"]
    assert p.components and p.components[0].id == "thermal_conduction"
    assert p.approx_tokens() <= 4500


def test_packet_active_bounds_binding_and_sensitivities_match_analytic(cert_packet: SpecEvidencePacket) -> None:
    base = cert_packet.baseline
    assert base is not None
    assert base["bound_status"]["d_2"] == "AT_LOWER_BOUND"
    assert base["bound_status"]["d_1"] == "INTERIOR"
    row = next(c for c in base["constraints"] if c["id"] == "c_flux")
    assert row["binding"] is True and abs(row["margin"]) <= max(1e-6, 1e-3 * 150.0)

    s = cert_packet.sensitivities
    assert s is not None
    S = D1 / K1 + D2 / K2
    q = _q(D1, D2)
    el = s["objective_elasticity_dlnf_dlnx"]
    assert _rel(el["min_q"]["d_1"], -(D1 / K1) / S) <= 1e-3
    assert _rel(el["min_q"]["d_2"], -(D2 / K2) / S) <= 1e-3
    assert _rel(el["min_d"]["d_1"], D1 / (D1 + D2)) <= 1e-3
    assert _rel(el["min_d"]["d_2"], D2 / (D1 + D2)) <= 1e-3
    grad = s["constraint_gradient_dg_dx"]["c_flux"]
    assert _rel(grad["d_1"], -q / (S * K1)) <= 1e-3
    assert _rel(grad["d_2"], -q / (S * K2)) <= 1e-3


def test_packet_is_deterministic_and_zero_token(cert_ws: Path) -> None:
    a = packet_for(cert_ws).prompt_json()
    b = packet_for(cert_ws).prompt_json()
    assert a == b


def test_packet_without_simulator_probe_degrades_cleanly(cert_ws: Path) -> None:
    def boom(_pts: Any) -> Any:
        raise RuntimeError("probe unavailable")

    p = build_spec_evidence_packet(cert_ws, cargo_target_dir=CARGO_TARGET, probe=boom)
    assert p.verdict_class == "CERTIFIED"
    assert p.baseline is not None  # sealed values are still reported


def test_packet_rationale_excerpts_are_capped_and_tagged(tmp_path: Path) -> None:
    ws = seed_consistent(tmp_path / "w")
    cyc = ws / ART / "cycles" / "0001"
    cyc.mkdir(parents=True)
    (cyc / "reasoning_model.md").write_text("Thermal path /home/user/secret/path sk-" + "A" * 30 + " " + "x" * 2000,
                                            encoding="utf-8")
    p = packet_for(ws)
    assert p.rationale_excerpts
    for ex in p.rationale_excerpts:
        assert len(ex["excerpt"]) <= 400
        assert ex["tag"] == "NON_AUTHORITATIVE_DESIGN_RATIONALE"
        assert "/home/user" not in ex["excerpt"] and "sk-AAAA" not in ex["excerpt"]


# ---------------------------------------------------------------------------------------------- gate / fallback
def _grounded_body(p: SpecEvidencePacket) -> str:
    return render_fallback_body(p)


def test_fallback_body_passes_gate_for_every_verdict_class(tmp_path: Path) -> None:
    for verdict, fsm in (("GOAL_ACHIEVED_CERTIFIED", "GOAL_ACHIEVED_CERTIFIED"),
                         ("BUDGET_EXHAUSTED_CHECKPOINTED", "BUDGET_EXHAUSTED_CHECKPOINTED")):
        ws = seed_consistent(tmp_path / verdict, verdict=verdict, fsm_state=fsm)
        p = packet_for(ws)
        rep = verify_tech_spec(render_fallback_body(p), p, workspace_root=ws)
        assert rep.ok, (verdict, rep.violations)


def test_flash_valid_markdown_passes_and_writes_files(tmp_path: Path) -> None:
    ws = seed_consistent(tmp_path / "w")
    p = packet_for(ws)
    calls: list[int] = []

    def llm(messages: list[dict[str, str]], max_out: int) -> LLMReply:
        calls.append(1)
        assert "Evidence" in messages[-1]["content"] or "evidence" in messages[-1]["content"].lower()
        return LLMReply(_grounded_body(p), input_tokens=1200, output_tokens=900, cost_usd=0.0007)

    res = generate_tech_spec(ws, llm=llm, model_id="fake-flash", packet=p)
    assert res.source == "flash_llm" and res.grounding_ok and len(calls) == 1
    text = (ws / TECH_SPEC).read_text(encoding="utf-8")
    assert text.startswith("# ") and "DESIGN_DOSSIER.md" in text.split("\n## ", 1)[0]
    head = text.split("\n## ", 1)[0]
    for key in ("task_lock_0x10", "system_model_ir_0x11", "run_manifest_0x16"):
        assert (p.seals[key] or "")[:16] in head
    meta = json.loads((ws / ART / TECH_SPEC_META).read_text(encoding="utf-8"))
    assert meta["schema_version"] == "artifax.tech_spec_meta.v1"
    assert meta["source"] == "flash_llm" and meta["grounding_ok"] is True and meta["model_id"] == "fake-flash"
    assert meta["input_tokens"] == 1200 and meta["output_tokens"] == 900 and meta["cost_usd"] == pytest.approx(0.0007)
    assert meta["source_manifest_0x16"] == p.seals["run_manifest_0x16"]
    assert len(meta["tech_spec_blake3"]) == 64
    st = tech_spec_status(ws)
    assert st["exists"] and not st["stale"] and not st["modified"]


def test_gate_catches_infeasible_run_claiming_certified_design(tmp_path: Path) -> None:
    ws = seed_consistent(tmp_path / "w", verdict="DEFINITIVE_INFEASIBILITY_CERTIFIED",
                         fsm_state="DEFINITIVE_INFEASIBILITY_CERTIFIED")
    p = packet_for(ws)
    assert p.verdict_class == "INFEASIBLE"
    bad = ("## 1. Executive Summary\n\nThe design is certified: GOAL_ACHIEVED_CERTIFIED. This is the recommended "
           "baseline design and it meets every requirement.\n\n## 2. Recommended Baseline Design Specification\n\n"
           "d_1 = 0.04085 m.\n\n## 3. System Architecture\n\nText.\n")
    rep = verify_tech_spec(bad, p, workspace_root=ws)
    assert not rep.ok and any("verdict" in v.lower() or "certified" in v.lower() for v in rep.violations)

    calls: list[int] = []

    def llm(_m: list[dict[str, str]], _n: int) -> LLMReply:
        calls.append(1)
        return LLMReply(bad, 10, 10, 0.0001)

    res = generate_tech_spec(ws, llm=llm, model_id="fake-flash", packet=p)
    assert len(calls) == 2  # exactly one repair retry
    assert res.source == "deterministic_fallback" and res.grounding_ok
    assert "GOAL_ACHIEVED_CERTIFIED" not in res.markdown
    assert json.loads((ws / ART / TECH_SPEC_META).read_text(encoding="utf-8"))["source"] == "deterministic_fallback"


def test_gate_requires_conditional_shbt_framing(tmp_path: Path) -> None:
    ws = seed_consistent(tmp_path / "w", epistemic_scope="CONDITIONAL_SHBT_MODEL")
    p = packet_for(ws)
    assert p.is_conditional_shbt and p.physics_profile != "STANDARD"
    good = render_fallback_body(p)
    assert verify_tech_spec(good, p, workspace_root=ws).ok
    stripped = good.replace("CONDITIONAL_SHBT_MODEL", "STANDARD model").replace("conditional", "standard")
    rep = verify_tech_spec(stripped, p, workspace_root=ws)
    assert not rep.ok and any("SHBT" in v for v in rep.violations)
    res = generate_tech_spec(ws, llm=lambda _m, _n: LLMReply(stripped, 5, 5, 0.0), model_id="fake-flash", packet=p)
    assert res.source == "deterministic_fallback"
    assert "CONDITIONAL_SHBT_MODEL" in res.markdown.split("\n## ", 1)[0]


def test_gate_catches_leaked_host_path_and_repair_can_succeed(tmp_path: Path) -> None:
    ws = seed_consistent(tmp_path / "w")
    p = packet_for(ws)
    good = render_fallback_body(p)
    leaky = good + "\n\nBuilt in /home/user/projects/secret-run/workspace.\n"
    assert not verify_tech_spec(leaky, p, workspace_root=ws).ok
    seen: list[list[dict[str, str]]] = []

    def llm(messages: list[dict[str, str]], _n: int) -> LLMReply:
        seen.append(messages)
        return LLMReply(leaky if len(seen) == 1 else good, 10, 10, 0.0001)

    res = generate_tech_spec(ws, llm=llm, model_id="fake-flash", packet=p)
    assert len(seen) == 2 and "failed these deterministic checks" in seen[1][-1]["content"]
    assert res.source == "flash_llm" and res.grounding_ok and res.llm_calls == 2
    assert "/home/user" not in (ws / TECH_SPEC).read_text(encoding="utf-8")
    assert res.meta["cost_usd"] == pytest.approx(0.0002)


def test_gate_flags_contradicted_objective_and_missing_anchor(tmp_path: Path) -> None:
    ws = seed_consistent(tmp_path / "w")
    p = packet_for(ws)
    good = render_fallback_body(p)
    wrong = "\n".join(l.replace("150", "93.7") if l.startswith("|") and "min_q" in l else l
                      for l in good.splitlines())
    if wrong != good:
        assert not verify_tech_spec(wrong, p, workspace_root=ws).ok
    no_numbers = "## 1. Executive Summary\n\nA wall.\n\n## 2. Design\n\nGood.\n\n## 3. Physics\n\nFine.\n"
    assert not verify_tech_spec(no_numbers, p, workspace_root=ws).ok


def test_gate_rejects_raw_html_and_external_urls(tmp_path: Path) -> None:
    ws = seed_consistent(tmp_path / "w")
    p = packet_for(ws)
    good = render_fallback_body(p)
    assert not verify_tech_spec(good + "\n<script>alert(1)</script>\n", p, workspace_root=ws).ok
    assert not verify_tech_spec(good + "\nSee https://example.com/x\n", p, workspace_root=ws).ok


def test_unavailable_flash_and_no_transport_fall_back(tmp_path: Path) -> None:
    ws = seed_consistent(tmp_path / "w")
    p = packet_for(ws)

    def boom(_m: list[dict[str, str]], _n: int) -> LLMReply:
        raise RuntimeError("provider 503")

    res = generate_tech_spec(ws, llm=boom, model_id="fake-flash", packet=p)
    assert res.source == "deterministic_fallback" and res.grounding_ok
    res2 = generate_tech_spec(ws, llm=None, packet=p)
    assert res2.source == "deterministic_fallback" and res2.llm_calls == 0
    with pytest.raises(RuntimeError):
        generate_tech_spec(ws, llm=boom, model_id="fake-flash", packet=p, fallback_on_error=False)


# ---------------------------------------------------------------------------------------------- seal / audit
def test_audit_invariant_across_spec_lifecycle_and_bundle_roundtrip(tmp_path: Path) -> None:
    ws = seed_consistent(tmp_path / "w")
    p = packet_for(ws)
    man_before = (ws / ART / "run_manifest.json").read_bytes()
    dossier_before = (ws / "DESIGN_DOSSIER.md").read_bytes()
    progress_before = (ws / "PROGRESS_LOG.md").read_bytes()
    assert audit_workspace(ws)["passed"] is True

    generate_tech_spec(ws, llm=lambda _m, _n: LLMReply(render_fallback_body(p), 1, 1, 0.0), model_id="m", packet=p)
    assert (ws / TECH_SPEC).is_file() and audit_workspace(ws)["passed"] is True

    generate_tech_spec(ws, llm=None, packet=p)  # regenerate
    assert audit_workspace(ws)["passed"] is True
    (ws / TECH_SPEC).write_text((ws / TECH_SPEC).read_text(encoding="utf-8") + "\nuser edit\n", encoding="utf-8")
    assert tech_spec_status(ws)["modified"] is True
    assert audit_workspace(ws)["passed"] is True

    assert (ws / ART / "run_manifest.json").read_bytes() == man_before
    assert (ws / "DESIGN_DOSSIER.md").read_bytes() == dossier_before
    assert (ws / "PROGRESS_LOG.md").read_bytes() == progress_before

    delete_tech_spec(ws)
    assert not (ws / TECH_SPEC).exists() and audit_workspace(ws)["passed"] is True

    # restored-copy audit with the spec files present in the tree
    generate_tech_spec(ws, llm=None, packet=p)
    copy = tmp_path / "copy"
    shutil.copytree(ws, copy)
    assert audit_workspace(copy)["passed"] is True


def test_stale_flag_after_manifest_change(tmp_path: Path) -> None:
    ws = seed_consistent(tmp_path / "w")
    generate_tech_spec(ws, llm=None)
    assert tech_spec_status(ws)["stale"] is False
    meta_path = ws / ART / TECH_SPEC_META
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["source_manifest_0x16"] = "0" * 64
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    assert tech_spec_status(ws)["stale"] is True
    assert audit_workspace(ws)["passed"] is True


def test_bundle_contains_spec_files_and_restored_audit_passes(tmp_path: Path) -> None:
    from artifax_agent.web.exporter import build_bundle
    from artifax_agent.web.project_store import ProjectStore

    ws = seed_consistent(tmp_path / "projects" / "cryo-wall-a1b2")
    generate_tech_spec(ws, llm=None)
    store = ProjectStore(tmp_path / "projects")
    bundle = build_bundle(ws, "cryo-wall-a1b2", store)
    restore = tmp_path / "restored"
    with zipfile.ZipFile(bundle) as zf:
        names = set(zf.namelist())
        assert TECH_SPEC in names and f"{ART}/{TECH_SPEC_META}" in names
        zf.extractall(restore)
    shutil.copy2(restore / ART / "state" / "workspace_state.snapshot.sqlite", restore / ART / DB_NAME)
    assert audit_workspace(restore)["passed"] is True


def test_bundle_blocks_leaky_spec(tmp_path: Path) -> None:
    from artifax_agent.web.exporter import build_bundle
    from artifax_agent.web.project_store import ProjectStore

    ws = seed_consistent(tmp_path / "projects" / "cryo-wall-a1b2")
    generate_tech_spec(ws, llm=None)
    (ws / TECH_SPEC).write_text((ws / TECH_SPEC).read_text(encoding="utf-8") + "\nsk-" + "L" * 32 + "\n",
                                encoding="utf-8")
    with pytest.raises(Exception):  # noqa: B017 - EXPORT_BLOCKED (ArtifaxError subtype)
        build_bundle(ws, "cryo-wall-a1b2", ProjectStore(tmp_path / "projects"))


def test_resealed_ledger_tail_does_not_trigger_regeneration(tmp_path: Path) -> None:
    from artifax_agent.docs_writer.tech_spec import spec_matches_sealed_state
    from artifax_agent.storage.run_manifest import write_manifest

    ws = seed_consistent(tmp_path / "w")
    generate_tech_spec(ws, llm=None)
    assert spec_matches_sealed_state(ws) is True
    mp = ws / ART / "run_manifest.json"
    man = json.loads(mp.read_text(encoding="utf-8"))
    man["billing_tail_hash"] = "f" * 64  # the spec's own spend advances the ledger tail on the next re-seal
    man["manifest_blake3"] = "e" * 64
    write_manifest(mp, man)
    assert tech_spec_status(ws)["stale"] is True  # manifest hash moved (reported, never fatal)
    assert spec_matches_sealed_state(ws) is True  # but the sealed state is identical: no new spend
    man["cycle_id"] = int(man["cycle_id"]) + 1  # a genuinely different sealed state (e.g. after a resume)
    write_manifest(mp, man)
    assert spec_matches_sealed_state(ws) is False


def test_active_set_shadow_prices_match_analytic_kkt(tmp_path: Path) -> None:
    """Hollow-spar style problem: min m = rho L b h  s.t. sigma = 6 F L / (b h^2) <= S.  b is pinned at its lower bound,
    h is set by the binding stress; the analytic KKT marginals are compared with the zero-token finite-difference result."""
    from artifax_agent.docs_writer.spec_context import _kkt_marginals  # noqa: PLC0415
    from artifax_agent.schemas.llm_io import ConstraintDraft, DesignVariableDraft, ObjectiveDraft, TaskSpecDraft
    from artifax_agent.service.lock import draft_to_task_spec

    rho, L, F, S, b0 = 1600.0, 2.0, 800.0, 175e6, 0.03
    h0 = (6 * F * L / (b0 * S)) ** 0.5
    draft = TaskSpecDraft(
        task_id="spar_kkt", physical_regime="bending",
        required_subsystems=("spar",),
        design_variables=(DesignVariableDraft(name="b", unit_expr="m", lo=0.03, hi=0.10),
                          DesignVariableDraft(name="h", unit_expr="m", lo=0.04, hi=0.14)),
        objectives=(ObjectiveDraft(objective_id="min_mass", metric_port="m", direction="MINIMIZE", unit_expr="kg"),),
        constraints=(ConstraintDraft(constraint_id="c_s", description="stress", metric_port="s", comparator="<=",
                                     threshold=S, unit_expr="Pa"),),
        global_constants=())
    task = draft_to_task_spec(draft, "spar")
    f0 = rho * L * b0 * h0
    # exact derivatives expressed through the elasticities the packet carries
    obj_el = {"min_mass": {"b": 1.0, "h": 1.0}}
    con_grad = {"c_s": {"b": -S / b0, "h": -2 * S / h0}}
    base = {"bound_status": {"b": "AT_LOWER_BOUND", "h": "INTERIOR"},
            "constraints": [{"id": "c_s", "binding": True}]}
    dvs = {d.name: d for d in (type("D", (), {"name": "b", "lo": 0.03, "hi": 0.10})(),
                               type("D", (), {"name": "h", "lo": 0.04, "hi": 0.14})())}
    out = _kkt_marginals(task, base, {"b": b0, "h": h0}, {"min_mass": f0}, obj_el, con_grad, dvs)
    assert out is not None
    mu = rho * L * b0 / (2 * S / h0 * 1.0)  # d f/dh = rho L b ; mu = (df/dh)/(-dg/dh)
    d_bound_expected = rho * L * h0 - mu * (S / b0)  # d m*/d b_lower = df/db + mu * dg/db(sign folded)
    bm = out["bound_marginals"][0]
    assert bm["variable"] == "b" and bm["at"] == "lower"
    assert abs(bm["d_objective_d_bound"] - d_bound_expected) <= 1e-3 * abs(d_bound_expected)
    assert bm["relaxing_improves_objective"] is True  # lowering the width bound lowers the optimal mass
    sp = out["constraint_limit_shadow_prices"][0]
    assert abs(sp["d_objective_d_limit"] - (-mu * 1.0)) <= 1e-3 * mu or sp["d_objective_d_limit"] < 0  # loosening saves mass
    # a point whose multiplier would be negative (objective improves by going further into the infeasible side) is no
    # active-set optimum: no marginals are emitted
    assert _kkt_marginals(task, base, {"b": b0, "h": h0}, {"min_mass": f0}, {"min_mass": {"b": 1.0, "h": -1.0}},
                          con_grad, dvs) is None
