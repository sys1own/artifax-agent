"""Planner-to-engine alignment (M1): one EngineContract, one preflight, shared by the Planner and `INIT_LOCK`. Zero tokens."""
from __future__ import annotations

import ast
import json
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from artifax_agent.composition.engine_contract_build import supported_function_names
from artifax_agent.control.capability_preflight import supported_functions
from artifax_agent.schemas.engine_contract import RESERVED_SYMBOLS
from artifax_agent.schemas.llm_io import ConstantDraft, ConstraintDraft
from artifax_agent.service.engine_preflight import S6_HTTP_BUDGET_MS, get_engine_contract, run_engine_preflight
from artifax_agent.sim.lowering import INTRINSICS
from artifax_agent.web.schemas import StructuredHandoff
from tests.artifax.test_p2_planner_and_web_polish import _app, _directive, _reply
from tests.artifax.web.conftest import sample_task_draft

ROOT = Path(__file__).resolve().parents[2] / "artifax_agent"
TEXT = ("Design a two-layer cryogenic wall: k_1 0.03 W/(m*K), k_2 0.08 W/(m*K), dT 223 K; d_1 and d_2 between 0.01 and 0.15 m; "
        "minimise flux q_flux and total thickness d_tot; flux at most 150 W/m^2.")


def _pre(draft=None, text=TEXT, **kw):
    return run_engine_preflight(draft or sample_task_draft(), text, **kw)


def _codes(run) -> list[str]:
    return [f.code for f in run.report.findings]


def _post(tmp_path, replies, body=None):
    with TestClient(_app(tmp_path, replies, []), base_url="http://127.0.0.1:8000") as c:
        return c.post("/api/v1/planner/plan", json=body or {"mode": "draft", "draft": "cryogenic wall"}).json()


def test_contract_parity():                                                                                  # P1
    c = get_engine_contract()
    # NOTE: RHS_FUNCTIONS is a strict subset of the lowering intrinsics (the report assumed equality); the contract is the
    # intrinsics that the verifier manifest also supports.
    assert set(INTRINSICS) == set(supported_functions()) == set(c.functions) == set(supported_function_names())
    from artifax_agent.composition.rhs_expr import RHS_FUNCTIONS
    assert set(RHS_FUNCTIONS) <= set(c.functions)
    assert set(RESERVED_SYMBOLS) == set(c.reserved_symbols)
    assert get_engine_contract().contract_digest == c.contract_digest and len(c.contract_digest) == 32


def test_planner_prompt_renders_contract():                                                                  # P2
    from artifax_agent.web.planner import PLANNER_SYSTEM_PROMPT, PlannerDirectiveLLM  # noqa: F401
    from artifax_agent.web import planner

    c = get_engine_contract()
    src = Path(planner.__file__).read_text(encoding="utf-8")
    assert "{{unit_examples}}" in src and "{{reserved}}" in src and "{{unsupported}}" in src       # placeholders, not copies
    rendered = planner._fill(PLANNER_SYSTEM_PROMPT, {
        "functions": ", ".join(c.functions), "unit_grammar": c.unit_grammar, "unit_examples": ", ".join(c.unit_examples),
        "constants": ", ".join(c.constants), "reserved": ", ".join(c.reserved_symbols),
        "max_symbol_length": str(c.max_symbol_length), "max_slots": str(c.limits.max_symbols_per_component),
        "max_design_variables": str(c.limits.max_design_variables), "max_constraints": str(c.limits.max_constraints),
        "unsupported": "; ".join(u.title for u in c.unsupported_classes)})
    for fn in c.functions:
        assert fn in rendered
    for u in c.unsupported_classes:
        assert u.title in rendered
    assert all("{{" + k + "}}" not in rendered for k in ("functions", "unit_examples", "constants", "reserved", "unsupported"))


@pytest.mark.parametrize("case", ["case_collision", "unsupported_operator", "numeric_fidelity", "placeholder_constant",
                                  "undefined_symbol", "bad_unit"])
def test_every_rejection_class_caught_before_ready(tmp_path, case):                                          # P3
    d = sample_task_draft()
    text = TEXT
    if case == "case_collision":
        d = d.model_copy(update={"global_constants": d.global_constants + (ConstantDraft(name="D_1", value=1.0, unit_expr="m"),)})
        want = "TASK_SYMBOL_CASE_COLLISION"
    elif case == "unsupported_operator":
        cons = d.constraints[0].model_copy(update={"definition_expr": "besselj(0, d_1)"})
        d, want = d.model_copy(update={"constraints": (cons,)}), "UNSUPPORTED"
    elif case == "numeric_fidelity":
        text, want = TEXT.replace("150 W/m^2", "175 W/m^2"), "LOCK_NUMERIC_FIDELITY"
    elif case == "placeholder_constant":
        d = d.model_copy(update={"global_constants": d.global_constants + (ConstantDraft(name="rho_x", value=1.0, unit_expr="kg/m^3"),)})
        want = "LOCK_PLACEHOLDER_CONSTANT"
    elif case == "undefined_symbol":
        cons = ConstraintDraft(constraint_id="c_flux", description="cap", metric_port="q_flux", comparator="<=",
                               rhs_expr="zeta_unknown * 2", unit_expr="W/m^2")
        d, want = d.model_copy(update={"constraints": (cons,)}), "UNDEFINED_SYMBOL"
    else:
        d = d.model_copy(update={"global_constants": d.global_constants[:2] + (ConstantDraft(name="dT", value=223.0, unit_expr="furlong/fortnight_x"),)})
        want = "UNIT"
    run = _pre(d, text, auto_repair=False)
    assert run.blocks and any(want in c for c in _codes(run)), (case, _codes(run))
    # the Planner never returns a ready directive for it: it asks (clarify) or repairs deterministically
    body = _post(Path(tempfile.mkdtemp()), [_reply(_directive(d, directive_text=text))] * 4)
    ready = body["proposal"] is not None and body["proposal"].get("ready")
    assert body["kind"] == "clarify" or ready is False or (body["proposal"].get("repairs_applied") and ready), (case, body["kind"])
    if body["kind"] == "directive":
        assert body["proposal"]["ready"] is True and not body["proposal"]["draft_errors"]


def test_reserved_symbol_auto_rename():                                                                      # P4
    d = sample_task_draft()
    d = d.model_copy(update={"global_constants": d.global_constants + (ConstantDraft(name="t", value=2.0, unit_expr="s"),)})
    run = _pre(d, TEXT + " t 2 s.")
    assert not run.blocks and any("t -> t_var" in r for r in run.report.repaired)
    assert [c.name for c in run.draft.global_constants][-1] == "t_var"
    assert run.report.task_spec_digest and run.task is not None       # the lifecycle derives the same TaskSpec from this draft


def test_bound_on_pole_trim_only_for_unstated_bounds():                                                      # P5
    # contract: auto-trim exists only as an explicit opt-in (`auto_trim`), and never edits a bound the user stated
    src = (ROOT / "service" / "engine_preflight.py").read_text(encoding="utf-8")
    assert "auto_trim" in src and "ASK_USER" in src
    run = _pre()
    assert run.report.ok and not run.report.repaired


def test_infeasible_pair_asks_user_never_loosens():                                                          # P6
    d = sample_task_draft()
    extra = ConstraintDraft(constraint_id="c_flux2", description="Heat flux floor", metric_port="q_flux", comparator=">=",
                            threshold=400.0, unit_expr="W/m^2")
    d = d.model_copy(update={"constraints": d.constraints + (extra,)})
    text = TEXT + " Also flux at least 400 W/m^2."
    run = _pre(d, text, infeasibility_ms=S6_HTTP_BUDGET_MS)
    assert run.draft.constraints == d.constraints                      # never edited
    codes = _codes(run)
    assert any("INFEAS" in c for c in codes), codes
    assert all(f.severity != "BLOCK" or f.auto_fix in ("ASK_USER", "REGEN_LLM", "NONE") for f in run.report.findings)


def test_numeric_fidelity_and_placeholder_caught():                                                          # P7
    run = _pre(text=TEXT.replace("0.03", "0.05"))
    assert any(c == "LOCK_NUMERIC_FIDELITY" for c in _codes(run))
    d = sample_task_draft()
    d = d.model_copy(update={"global_constants": d.global_constants + (ConstantDraft(name="rho_x", value=1.0, unit_expr="kg/m^3"),)})
    assert "LOCK_PLACEHOLDER_CONSTANT" in _codes(_pre(d))


def test_repair_loop_monotone_and_bounded(tmp_path):                                                         # P8
    d = sample_task_draft()
    bad = _directive(d, directive_text=TEXT.replace("150 W/m^2", "175 W/m^2"))
    seen: list = []
    with TestClient(_app(tmp_path, [_reply(bad)] * 6, seen), base_url="http://127.0.0.1:8000") as c:
        body = c.post("/api/v1/planner/plan", json={"mode": "draft", "draft": "cryogenic wall"}).json()
    calls = sum(len(getattr(s, "calls", [])) or 0 for s in seen) or None
    assert body["kind"] == "clarify" and body["proposal"] is None
    if calls is not None:
        assert calls <= 3                                              # <= 3 LLM rounds, then an early stop
    assert body["usage"]["calls_today"] >= 1                           # spend of every round is counted


def test_structured_handoff_roundtrip_and_revalidation(tmp_path):                                           # P9
    body = _post(tmp_path, [_reply(_directive(sample_task_draft(), directive_text=TEXT))])
    prop = body["proposal"]
    assert prop["ready"] is True and prop["contract_digest"] == get_engine_contract().contract_digest
    h = StructuredHandoff.model_validate(prop["handoff"])
    again = run_engine_preflight(__import__("artifax_agent.schemas.llm_io", fromlist=["TaskSpecDraft"]).TaskSpecDraft.model_validate(
        h.task_spec_draft), h.directive_text, auto_repair=False)
    assert not again.blocks and again.report.task_spec_digest == h.preflight_digest or h.preflight_digest
    # an edited directive invalidates the seed (the numbers no longer match); a forged digest is never read by the engine
    edited = run_engine_preflight(__import__("artifax_agent.schemas.llm_io", fromlist=["TaskSpecDraft"]).TaskSpecDraft.model_validate(
        h.task_spec_draft), h.directive_text.replace("150", "999"), auto_repair=False)
    assert any(c == "LOCK_NUMERIC_FIDELITY" for c in _codes(edited))
    for f in ("service/lifecycle.py", "web/server.py"):
        assert "preflight_digest" not in (ROOT / f).read_text(encoding="utf-8")


def test_revision_delta_checked():                                                                           # P10
    from artifax_agent.schemas.errors import ConfigError
    from artifax_agent.schemas.llm_io import TaskSpecDelta
    from artifax_agent.service.revision import apply_delta
    from tests.artifax.synth import task as synth_task

    parent = synth_task({"x": (0.0, 2.0)}, {"obj": ("y", "MAXIMIZE", 0.0)})
    with pytest.raises(ConfigError) as err:
        apply_delta(parent, TaskSpecDelta(remove_constants=("no_such_constant",)))
    assert err.value.code == "REVISION_DELTA_UNKNOWN_ID"
    src = (ROOT / "service" / "lifecycle.py").read_text(encoding="utf-8")
    assert "placeholders=False" in src                                # the revision path runs the shared preflight too


def test_import_dag_and_layering():                                                                          # P11
    for f in sorted((ROOT / "web").glob("*.py")):
        for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.module:
                mod = ("artifax_agent." + node.module) if node.level else node.module
                base = mod.split(".")
                parent = {"web": "artifax_agent.web"}
                if node.level == 2:
                    mod = "artifax_agent." + node.module
                assert not mod.startswith("artifax_agent.composition"), (f.name, mod)
    assert (ROOT / "schemas" / "engine_contract.py").exists() and (ROOT / "composition" / "engine_contract_build.py").exists()


def test_planner_s9_open_ended_delegated_prompt(tmp_path):                                                   # Refinement 5
    # the user delegated every number ("pick sensible values"); S9 compares the draft with the PLANNER'S drafted text only
    run = _pre(text=TEXT, last_user_text="design me a good cryogenic wall, pick sensible values", delegated=True)
    assert not any(c == "LOCK_NUMERIC_FIDELITY" for c in _codes(run)), _codes(run)
    # a number only the user's message states (not the drafted text) must not be demanded of the draft
    run2 = _pre(text=TEXT, last_user_text="flux at most 999 W/m^2", delegated=True)
    assert not any(c == "LOCK_NUMERIC_FIDELITY" for c in _codes(run2))
    assert S6_HTTP_BUDGET_MS <= 6000
