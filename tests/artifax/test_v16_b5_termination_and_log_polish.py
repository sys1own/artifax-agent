"""v1.6 zero-token regression tests: B5 termination hygiene and Web log projector polish."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from artifax_agent.control import bottleneck as bn
from artifax_agent.control.termination import TerminationState, evaluate_termination
from artifax_agent.schemas.llm_io import DesignVariableDraft, ObjectiveDraft, TaskSpecDraft
from artifax_agent.service.lock import draft_to_task_spec
from artifax_agent.web.log_projector import ProjectorContext, project_event


def _task(n_objectives: int):
    objs = tuple(ObjectiveDraft(objective_id=f"o{i}", metric_port=f"m{i}", direction="MINIMIZE" if i % 2 == 0 else "MAXIMIZE",
                                unit_expr="m", hypervolume_ref=10.0) for i in range(n_objectives))
    return draft_to_task_spec(TaskSpecDraft(
        task_id="b5_probe", physical_regime="probe", required_subsystems=("core",),
        design_variables=(DesignVariableDraft(name="x", unit_expr="m", lo=1.0, hi=2.0),), objectives=objs), "probe")


def _closed_front_inputs(task):
    ir = SimpleNamespace(components=[SimpleNamespace(component_id="c", fidelity_tier=2, ports=())], wires=())
    front = {"slacks": {}, "min_margin": None, "objectives": {o.objective_id: 1.0 for o in task.objectives}}
    return ir, {"pareto": [front], "extrapolation_alerts": [], "hypervolume": 1.0}


@pytest.fixture
def closed(monkeypatch):
    monkeypatch.setattr(bn, "open_metrics", lambda ir, task: [])
    monkeypatch.setattr(bn, "rhs_gaps", lambda ir, task: {})


def test_multi_objective_closed_model_never_dispatches_a_scalar_upper_bound(closed) -> None:
    task = _task(2)
    ir, opt = _closed_front_inputs(task)
    assert bn.rank_bottlenecks(task, ir, opt=opt) == []                    # NO_BOTTLENECK: zero-token plateau observations


def test_single_objective_gets_exactly_one_attempt_after_a_refused_bound(closed) -> None:
    task = _task(1)
    ir, opt = _closed_front_inputs(task)
    first = bn.rank_bottlenecks(task, ir, opt=opt)
    assert [b.bottleneck_id for b in first] == ["B5:o0"]
    # the FSM records the refusal (`UPPER_BOUND_NOT_COMPOSABLE`) in `bound_attempts`, which feeds `resolved_bounds`
    again = bn.rank_bottlenecks(task, ir, opt=opt, resolved_bounds={"o0"})
    assert again == []


def test_no_bottleneck_cycles_settle_a_closed_full_coverage_model_on_the_plateau() -> None:
    task = _task(2)
    front = [{"objectives": {"o0": 1.0, "o1": 2.0}}]
    st = TerminationState(task=task, closure_complete=True, front=front, hv_history=[1.0, 1.0, 1.0], coverage_ok=True,
                          hv_ref_valid=True, anchors_polished=True, endpoint_verified=True)
    verdict, reason = evaluate_termination(st)
    assert verdict == "PARETO_CONVERGED_CERTIFIED" and "plateau" in reason
    st.hv_history = [1.0, 1.0]
    assert evaluate_termination(st)[0] is None                              # not before the window is full


# ------------------------------------------------------------------------------------------------------------- web log
def _texts(frames):
    return [f.data["text"] for f in frames if f.event_type == "log"]


def test_retrying_is_omitted_on_the_rejection_that_ends_the_attempts() -> None:
    ctx = ProjectorContext(project_id="p-0001", run_id="r")
    base = {"kind": "TARGET_FORM_PREFLIGHT_REJECTED", "cycle": 3, "ts": "2026-12-19T10:00:00Z", "target": "X", "error": "e",
            "max_attempts": 4}
    mid = _texts(project_event({**base, "attempt": 2}, ctx))[0]
    last = _texts(project_event({**base, "attempt": 4}, ctx))[0]
    stalled = _texts(project_event({**base, "attempt": 2, "final": True}, ctx))[0]
    bound = _texts(project_event({**base, "kind": "BOUND_FORM_PREFLIGHT_REJECTED"}, ctx))[0]
    assert mid.endswith("(no cost); retrying")
    assert last == stalled == bound == "Verification target rejected locally (no cost)"
    legacy = _texts(project_event({k: v for k, v in base.items() if k != "max_attempts"} | {"attempt": 1}, ctx))[0]
    assert legacy.endswith("retrying")                                      # an old journal line without the bound keeps its text


def test_form_projection_emits_the_attempt_bound_and_the_final_flag(monkeypatch) -> None:
    from artifax_agent.control import llm_agent

    events: list[tuple[str, dict]] = []

    class _Agent(llm_agent.OuterLLMAgent):
        def __init__(self) -> None:           # no network, no governor
            self.calls = []
            self.tiers = SimpleNamespace(fast_model="f")

        def _emit(self, kind, payload):
            events.append((kind, dict(payload)))

        def _structured(self, **kw):
            return SimpleNamespace(ok=True, parsed={"schema_version": "x"}, error="", input_tokens=1, output_tokens=1,
                                   tier_used="fast")

    monkeypatch.setattr(llm_agent, "preflight_form", lambda form, **kw: f"bad {len(events)}")
    agent = _Agent()
    with pytest.raises(llm_agent.TranslationFailed):
        agent.project_target_form("conclusion", "PARAM_SWEEP_UNIVERSAL", {"design_variables": [], "locked_constants": []},
                                  cycle_id=1)
    rej = [p for k, p in events if k == "TARGET_FORM_PREFLIGHT_REJECTED"]
    assert rej and all(p["max_attempts"] == llm_agent.MAX_PROJECTION_ATTEMPTS for p in rej)
    assert rej[-1]["final"] is True and rej[-1]["attempt"] == llm_agent.MAX_PROJECTION_ATTEMPTS


def test_diagnosing_line_announces_the_next_cycle() -> None:
    ctx = ProjectorContext(project_id="p-0002", run_id="r")
    [log, *_] = [f for f in project_event({"kind": "STATE", "state": "DIAGNOSE_SIM_BOTTLENECK", "cycle": 4,
                                           "ts": "2026-12-19T10:00:00Z"}, ctx) if f.event_type == "log"]
    assert log.data["text"] == "Cycle 5 · diagnosing the biggest bottleneck" and log.data["cycle"] == 5
    first = _texts(project_event({"kind": "STATE", "state": "INIT", "cycle": 0, "ts": "2026-12-19T09:59:59Z"}, ctx))
    assert first == ["Cycle 1 · diagnosing the biggest bottleneck"]


def _stream_log(tmp_path, lines):
    from fastapi.testclient import TestClient

    from artifax_agent.service import ART
    from artifax_agent.web.config import WebConfig
    from artifax_agent.web.server import create_app

    from .web.conftest import PRICING_FIXTURE, seed_workspace

    cfg = WebConfig(projects_dir=tmp_path / "projects", provider="test", reasoning_model="fake-pro", fast_model="fake-flash",
                    pricing=PRICING_FIXTURE, runner="thread")
    pid = "cryo-wall-a1b2"
    ws = seed_workspace(cfg.projects_dir / pid)
    (ws / ART / "events.jsonl").write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    app = create_app(cfg)
    app.state.rate_limits_enabled = False
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        r = c.get(f"/api/v1/projects/{pid}/stream?once=true")
    frames = [json.loads(ln[6:]) for ln in r.text.splitlines() if ln.startswith("data: ")]
    return [f["data"]["text"] for f in frames if f["type"] == "log" and f["data"].get("text")], frames


@pytest.mark.parametrize("verdict, line", [
    ("PARETO_CONVERGED_CERTIFIED", "Pareto front converged and certified ✓"),
    ("GOAL_ACHIEVED_CERTIFIED", "Goal achieved and certified ✓"),
    ("DEFINITIVE_INFEASIBILITY_CERTIFIED", "Directive proven infeasible ✓"),
])
def test_terminal_verdict_line_follows_the_dossier_line_and_cycle_done_precedes_the_next_diagnosis(tmp_path, verdict, line) -> None:
    lines = [{"kind": "STATE", "state": "EVALUATE_TERMINATION", "cycle": 1, "ts": "2026-12-19T10:00:01Z"},
             {"kind": "STATE", "state": "DIAGNOSE_SIM_BOTTLENECK", "cycle": 1, "ts": "2026-12-19T10:00:02Z"},
             {"kind": "STATE", "state": "PROPOSE_HYPOTHESIS", "cycle": 2, "ts": "2026-12-19T10:00:03Z"},
             {"kind": "STATE", "state": "EVALUATE_TERMINATION", "cycle": 2, "ts": "2026-12-19T10:00:04Z"},
             {"kind": "STATE", "state": "FINALIZE_DOSSIER", "cycle": 2, "ts": "2026-12-19T10:00:05Z"},
             {"kind": "STATE", "state": verdict, "cycle": 2, "ts": "2026-12-19T10:00:06Z"},
             {"kind": "WEB_RUN_ENDED", "exit": "finished", "verdict": verdict, "cycles": 2, "spent_usd": 0.02,
              "ts": "2026-12-19T10:00:07Z"}]
    texts, frames = _stream_log(tmp_path, lines)
    idx = {p: next(i for i, t in enumerate(texts) if t.startswith(p)) for p in
           ("Cycle 1 done", "Cycle 2 · diagnosing", "Cycle 2 done", "Writing the design dossier", line)}
    assert idx["Cycle 1 done"] < idx["Cycle 2 · diagnosing"]
    assert idx["Cycle 2 done"] < idx["Writing the design dossier"] < idx[line]
    assert texts.count(line) == 1                                           # exactly once, never duplicated
    kinds = [f["type"] for f in frames]
    assert kinds.index("run_terminal") > max(i for i, f in enumerate(frames) if f["type"] == "log" and f["data"].get("text") == line)


def test_terminal_verdict_line_is_not_repeated_after_the_tech_spec_lines(tmp_path) -> None:
    """Live C2 finding: the STATE terminal and WEB_RUN_ENDED both projected the verdict; the tech-spec lines between broke adjacency."""
    v = "PARETO_CONVERGED_CERTIFIED"
    line = "Pareto front converged and certified ✓"
    lines = [{"kind": "STATE", "state": "EVALUATE_TERMINATION", "cycle": 1, "ts": "2026-12-19T10:00:01Z"},
             {"kind": "STATE", "state": "FINALIZE_DOSSIER", "cycle": 1, "ts": "2026-12-19T10:00:02Z"},
             {"kind": "STATE", "state": v, "cycle": 1, "ts": "2026-12-19T10:00:03Z"},
             {"kind": "TECH_SPEC_PROGRESS", "phase": "start", "text": "Writing technology specification…", "ts": "2026-12-19T10:00:04Z"},
             {"kind": "TECH_SPEC_PROGRESS", "phase": "ready", "text": "Technology specification ready", "ts": "2026-12-19T10:00:05Z"},
             {"kind": "WEB_RUN_ENDED", "exit": "finished", "verdict": v, "cycles": 1, "spent_usd": 0.01, "ts": "2026-12-19T10:00:06Z"}]
    texts, _ = _stream_log(tmp_path, lines)
    assert texts.count(line) == 1
    assert texts.index("Writing the design dossier…") < texts.index(line)
