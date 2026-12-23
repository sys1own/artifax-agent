"""Lifecycle and UI polish: resume vs. revision, a Stop before the lock, empirical validity ranges, reporting wording.
Zero live tokens."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from artifax_agent.docs_writer.dossier import _expr_to_latex
from artifax_agent.docs_writer.progress_log import render_cycle
from artifax_agent.schemas.falsum_envelope import BudgetExceededAbort
from artifax_agent.schemas.llm_io import (ConstantDraft, ConstraintDraft, DesignVariableDraft, GoverningEquationDraft,
                                          ObjectiveDraft, TaskSpecDraft)
from artifax_agent.service import ART, DB_NAME, LEDGER_NAME
from artifax_agent.service.readonly import audit_workspace, never_locked, open_db
from artifax_agent.web.revision_scope import only_asks_to_resume
from artifax_agent.docs_writer.dossier import component_validity_notes
from artifax_agent.service.validity import declared_ranges, validity_notes
from artifax_agent.storage.billing_ledger import BillingLedger
from artifax_agent.storage.state_db import utc_now
from artifax_agent.web import worker
from artifax_agent.web.revision_scope import asks_for_no_change
from tests.artifax.web.conftest import sample_task_draft, seed_workspace

STATIC = Path(__file__).resolve().parents[3] / "artifax_agent" / "static"
SPEND = {"cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0, "usd": 0.0}

# ------------------------------------------------------------------------------------------ resume vs revision (P1-4)

RESUME_PHRASINGS = ["Resume this run with the updated budget cap.", "continue", "please keep going",
                    "carry on with the raised budget of $0.20", "Resume with 3 more cycles", "try again"]
CHANGE_REQUESTS = ["Tighten the deflection limit.", "set T_max to 400 K", "make it lighter", "use titanium instead",
                   "Also enforce a maximum tip rotation.", "d2 <= 0.05", "switch the material and resume"]


def _parent_spec() -> dict:
    return sample_task_draft().model_dump(mode="json")


@pytest.mark.parametrize("text", RESUME_PHRASINGS)
def test_a_resume_phrasing_is_not_a_revision(text):
    assert asks_for_no_change(text, _parent_spec())


@pytest.mark.parametrize("text", CHANGE_REQUESTS)
def test_a_real_change_request_is_a_revision(text):
    assert not asks_for_no_change(text, _parent_spec())


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_composer_offers_a_choice_for_the_same_phrasings():
    script = ("const app = require(process.argv[1]);"
              "const [resume, change] = JSON.parse(process.argv[2]);"
              "process.stdout.write(JSON.stringify([resume.map(t => app.resolveAutoIntent(t, 'BUDGET_CAPPED')),"
              " change.map(t => app.resolveAutoIntent(t, 'BUDGET_CAPPED'))]));")
    done = subprocess.run(["node", "-e", script, str(STATIC / "app.js"), json.dumps([RESUME_PHRASINGS, CHANGE_REQUESTS])],
                          capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert done.returncode == 0, done.stderr
    resume, change = json.loads(done.stdout)
    assert set(resume) == {"choose"} and set(change) == {"iterate"}


def test_the_server_refuses_a_revision_that_changes_nothing_before_any_child_exists(client, certified_project, web_cfg):
    before = sorted(p.name for p in web_cfg.projects_dir.iterdir())
    res = client.post(f"/api/v1/projects/{certified_project}/revisions", json={
        "directive": "Resume this run with the updated budget cap.", "intent": "iterate", "budget": {"preset": "quick"}})
    assert res.status_code == 409, res.text
    assert "REVISION_NO_CHANGE" in res.text
    assert sorted(p.name for p in web_cfg.projects_dir.iterdir()) == before


# ------------------------------------------------------------------------------------------- stop before lock (P2-6)

def _provisional_row(ws: Path) -> None:
    (ws / ART).mkdir(parents=True, exist_ok=True)
    BillingLedger(ws / ART / LEDGER_NAME)
    db = open_db(ws, read_only=False)
    try:
        with db.begin_immediate() as cur:
            cur.execute("INSERT INTO runs (run_id, task_lock_digest, task_spec_json, budget_limits_json, fsm_state,"
                        " started_at_utc, updated_at_utc) VALUES (?,?,?,?,?,?,?)",
                        ("run_prelock", "0" * 64, "{}", "{}", "INIT_LOCK", utc_now(), utc_now()))
    finally:
        db.close()


def test_a_stop_during_init_lock_is_recorded_as_interrupted_not_budget_capped(tmp_path, monkeypatch):
    def stopped(ws, **_kw):
        _provisional_row(Path(ws))
        raise BudgetExceededAbort("user_stop", 0.0, 0.0, "stopped by user (USER_STOP)")

    monkeypatch.setattr(worker, "start_run", stopped)
    job = {"intent": "start", "goal": "g", "physics_profile": "standard", "limits": {}}
    monkeypatch.setattr(worker.BudgetLimits, "model_validate", classmethod(lambda cls, value: None))
    worker.run_job(tmp_path, job, pricing={})
    ended = [json.loads(x) for x in (tmp_path / ART / "events.jsonl").read_text(encoding="utf-8").splitlines()][-1]
    assert ended["kind"] == "WEB_RUN_ENDED"
    assert ended["verdict"] is None and ended["locked"] is False and ended["next"] == ["start"]
    report = audit_workspace(tmp_path)
    assert report["passed"] and report["state"] == "INTERRUPTED_BEFORE_LOCK" and report["sealed"] is False


def test_a_budget_wall_during_init_lock_offers_start_and_audits_as_never_locked(tmp_path, monkeypatch):
    def walled(ws, **_kw):
        _provisional_row(Path(ws))
        db = open_db(Path(ws), read_only=False)
        try:
            with db.begin_immediate() as cur:       # the clamped reasoning call leaves its own diagnostics
                cur.execute("INSERT INTO diagnostics (run_id, cycle_id, seq, kind, payload_json) VALUES (?,0,0,?,?)",
                            ("run_prelock", "REASONING_TRUNCATED", "{}"))
        finally:
            db.close()
        raise BudgetExceededAbort("cost_usd", 0.015, 0.015, "budget cap")

    monkeypatch.setattr(worker, "start_run", walled)
    monkeypatch.setattr(worker.BudgetLimits, "model_validate", classmethod(lambda cls, value: None))
    worker.run_job(tmp_path, {"intent": "start", "goal": "g", "physics_profile": "standard", "limits": {}}, pricing={})
    ended = [json.loads(x) for x in (tmp_path / ART / "events.jsonl").read_text(encoding="utf-8").splitlines()][-1]
    assert ended["verdict"] is None and ended["locked"] is False and ended["next"] == ["start"]
    assert audit_workspace(tmp_path)["state"] == "INTERRUPTED_BEFORE_LOCK"


def test_blanking_the_task_of_a_sealed_workspace_is_still_tamper(tmp_path):
    seed_workspace(tmp_path)
    assert audit_workspace(tmp_path)["passed"]
    db = open_db(tmp_path, read_only=False)
    try:
        with db.begin_immediate() as cur:
            cur.execute("UPDATE runs SET task_lock_digest=?, task_spec_json='{}', terminal_verdict=NULL, current_cycle=0",
                        ("0" * 64,))
    finally:
        db.close()
    assert (tmp_path / ART / DB_NAME).is_file() and not never_locked(tmp_path)
    assert not audit_workspace(tmp_path)["passed"]


# ------------------------------------------------------------------------------------ empirical validity (P2-10)

def _film_law(description: str, rhs: str = "0.023*Re^0.8*Pr^0.4"):
    return TaskSpecDraft(
        task_id="film", physical_regime="turbulent film", required_subsystems=("tube",),
        design_variables=(DesignVariableDraft(name="v", unit_expr="1", lo=1.0, hi=2.0),),
        global_constants=(ConstantDraft(name="Pr", value=4.0, unit_expr="1"),
                                        ConstantDraft(name="k_re", value=4000.0, unit_expr="1")),
        objectives=(ObjectiveDraft(objective_id="nu", metric_port="Nu", direction="MAXIMIZE", unit_expr="1"),),
        constraints=(ConstraintDraft(constraint_id="floor", description="floor", metric_port="Nu", comparator=">=",
                                     threshold=1.0, unit_expr="1"),),
        governing_equations=(GoverningEquationDraft(equation_id="re", lhs_expr="Re", rhs_expr="k_re*v", unit_expr="1"),
                             GoverningEquationDraft(equation_id="nu", lhs_expr="Nu", rhs_expr=rhs, unit_expr="1",
                                                    description=description)))


def test_declared_ranges_are_read_from_a_law_description():
    assert declared_ranges("Dittus-Boelter, valid for Re >= 10,000.") == [("Re", 10000.0, float("inf"))]
    assert declared_ranges("applicable for 0.7 <= Pr <= 160") == [("Pr", 0.7, 160.0)]
    assert declared_ranges("Re >= 4000 keeps the flow turbulent") == []


def test_a_box_that_leaves_the_declared_range_is_disclosed():
    notes = validity_notes(_film_law("valid for Re >= 1e4"), {"Nu"})
    assert len(notes) == 1 and "Re spans [4e+03, 8e+03]" in notes[0]
    assert validity_notes(_film_law("valid for Re >= 1000"), {"Nu"}) == []


def test_an_assumed_fitted_correlation_without_a_range_is_disclosed_and_a_user_law_is_not():
    assert "no declared validity range" in validity_notes(_film_law(""), {"Nu"})[0]
    assert validity_notes(_film_law(""), set()) == []
    assert validity_notes(_film_law("", rhs="4*Pr^0.5"), {"Nu"}) == []


# -------------------------------------------------------------------------------------------- reporting polish (P3)

def test_greek_identifier_heads_render_as_greek_letters():
    out = _expr_to_latex("sigma_max <= rho*delta_max + eps*Delta_T + sqrt(etaX)")
    for token in (r"\sigma_{\mathrm{max}}", r"\rho", r"\delta_{\mathrm{max}}", r"\varepsilon", r"\Delta_{\mathrm{T}}"):
        assert token in out
    assert "etaX" in out and r"\\" not in out


def test_the_cycle_log_names_the_addressed_bottleneck_and_closes_backticks():
    text = render_cycle({"cycle_id": 2, "started_utc": "t", "top_bottleneck": "B1", "notes": ["unknown name `x' here"],
                         "proposal": {"mode": "B", "intent": "BOUND", "target_id": "T", "component": "c",
                                      "subsystem": "s", "bottleneck": "B3"}}, spend=SPEND, remaining=SPEND)
    assert "Bottleneck addressed this cycle: B3" in text and text.count("`") % 2 == 0


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_composer_keeps_the_cap_and_review_label():
    source = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "localStorage.getItem('artifax.budget')" in source and "'Auto-fill & Review'" in source
    assert "rec.logEl.hidden = !!detail.verdict && !rec.logEl.children.length" in source


@pytest.mark.parametrize("message,resume_only", [
    ("Resume this run with the updated budget cap.", True), ("please continue", True),
    ("retry the run with a $0.20 budget cap", True), ("Design a continuous conveyor roller", False),
    ("Resume the design of a lighter beam", False), ("continue with a titanium spar", False),
    ("Help me design a battery pack", False)])
def test_only_a_bare_request_to_carry_on_is_refused_as_a_new_design(message, resume_only):
    assert only_asks_to_resume(message) is resume_only


def test_an_interrupted_project_never_reads_resume_as_a_new_design(client, web_cfg):
    pid = client.post("/api/v1/projects", json={"display_name": "interrupted"}).json()["project_id"]
    res = client.post(f"/api/v1/projects/{pid}/run", json={
        "directive": "Resume this run with the updated budget cap.", "budget": {"preset": "quick"}})
    assert res.status_code == 409 and "NOTHING_TO_RESUME" in res.text, res.text


def test_a_fitted_correlation_certified_by_the_search_is_disclosed():
    from types import SimpleNamespace

    def law(num, den):
        return {"kind": "assign", "target": "y", "expr": {"kind": "binary", "op": "pow", "lhs": {"kind": "sym", "name": "Re"},
                                                         "rhs": {"kind": "const", "num": num, "den": den}}}

    def component(ident, eq):
        port = SimpleNamespace(name="Re", domain_lo=979.0, domain_hi=18364.0)
        return SimpleNamespace(component_id=ident, equations=[eq], ports_with_role=lambda _role: [port])

    compiled = law("4", "5")
    compiled["expr"]["rhs"] = {"kind": "binary", "op": "div", "lhs": {"kind": "const", "num": "4", "den": "1"},
                               "rhs": {"kind": "const", "num": "5", "den": "1"}}
    assert component_validity_notes(SimpleNamespace(components=[component("film", compiled)]))
    ir = SimpleNamespace(components=[component("film", law("4", "5")), component("root", law("1", "3")),
                                     component("square", law("2", "1"))])
    notes = component_validity_notes(ir)
    assert len(notes) == 1 and notes[0].startswith("film: fitted correlation (exponent 0.8)")
    assert "Re in [979, 1.84e+04]" in notes[0] and "unverified" in notes[0]
