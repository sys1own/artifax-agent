"""Web log projection accuracy: per-cycle reasoning lines, truthful translation failures, chronological `Cycle N done`."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from artifax_agent.service import ART
from artifax_agent.web.config import WebConfig
from artifax_agent.web.log_projector import ProjectorContext, project_event, translation_failure_reason
from artifax_agent.web.server import create_app

from .conftest import PRICING_FIXTURE, seed_workspace

SENTINEL = "sk-SentinelKeyValue12345678901234"


def _texts(frames):
    return [f.data["text"] for f in frames if f.event_type == "log"]


def test_reasoning_saved_is_projected_once_per_cycle_for_every_cycle() -> None:
    ctx = ProjectorContext(project_id="reason-0001", run_id="run_1")
    seen = []
    for cycle in (1, 2, 3):
        for i in range(2):  # a second artifact in the same cycle stays silent
            seen.append((cycle, _texts(project_event({"kind": "REASONING_ARTIFACT", "text": "SENTINEL_PROSE", "cycle": cycle,
                                                      "ts": f"2026-12-18T10:00:{cycle}{i}Z"}, ctx))))
    assert [t for c, t in seen if t] == [["Reasoning saved for audit"]] * 3
    assert [c for c, t in seen if t] == [1, 2, 3]


@pytest.mark.parametrize("error, reason", [
    ("candidate_component_id radconv_plate_surface_ts is already active", "its component id was already in use"),
    ("target_subsystem: String should match pattern '^[a-z][a-z0-9_]{1,47}$'", "an identifier had an invalid format"),
    ("shbt_law_id: Input should be a valid string; fidelity_tier: Field required", "the output did not match the expected schema"),
    ("no JSON object", "the output was not valid JSON"),
    ("supersedes_component_id must be an active component ['a']", "it superseded an unknown component"),
    ("something odd " + SENTINEL, "the output failed validation"),
])
def test_exhausted_translation_failure_names_a_safe_reason_and_never_claims_a_retry(error, reason) -> None:
    ctx = ProjectorContext(project_id="fail-0001", run_id="run_1")
    ev = {"kind": "TRANSLATION_FAILED", "step": "PROPOSE_HYPOTHESIS", "schema": "HypothesisProposal", "error": error,
          "cycle": 2, "ts": "2026-12-18T10:00:07Z"}
    [frame] = project_event(ev, ctx)
    text = frame.data["text"]
    assert translation_failure_reason(error) == reason and reason in text
    assert "retrying" not in text.lower() and "could not be parsed" not in text
    assert text.startswith("Cycle 2 · ") and "nothing was verified" in text and frame.data["level"] == "warn"
    for leak in (SENTINEL, "radconv_plate_surface_ts", "a-z0-9_", "{", "Traceback"):
        assert leak not in text


def _stream_log(tmp_path, lines):
    cfg = WebConfig(projects_dir=tmp_path / "projects", provider="test", reasoning_model="fake-pro",
                    fast_model="fake-flash", pricing=PRICING_FIXTURE, runner="thread")
    pid = "cryo-wall-a1b2"
    ws = seed_workspace(cfg.projects_dir / pid)
    (ws / ART / "events.jsonl").write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    app = create_app(cfg)
    app.state.rate_limits_enabled = False
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        r = c.get(f"/api/v1/projects/{pid}/stream?once=true")
    frames = [json.loads(ln[6:]) for ln in r.text.splitlines() if ln.startswith("data: ")]
    return [(f["data"]["text"], f["ts"]) for f in frames if f["type"] == "log" and f["data"].get("text")]


def test_cycle_done_is_projected_before_the_next_cycle_and_stamped_with_its_own_last_event(tmp_path) -> None:
    lines = [{"kind": "STATE", "state": "EVALUATE_TERMINATION", "cycle": 1, "ts": "2026-12-18T10:00:01Z"},
             {"kind": "STATE", "state": "DIAGNOSE_SIM_BOTTLENECK", "cycle": 1, "ts": "2026-12-18T10:00:02Z"},
             {"kind": "STATE", "state": "PROPOSE_HYPOTHESIS", "cycle": 2, "ts": "2026-12-18T10:00:03Z"},
             {"kind": "STATE", "state": "EVALUATE_TERMINATION", "cycle": 2, "ts": "2026-12-18T10:00:04Z"},
             {"kind": "STATE", "state": "FINALIZE_DOSSIER", "cycle": 2, "ts": "2026-12-18T10:00:05Z"},
             {"kind": "WEB_RUN_ENDED", "exit": "finished", "verdict": "GOAL_ACHIEVED_CERTIFIED", "cycles": 2,
              "spent_usd": 0.02, "ts": "2026-12-18T10:00:06Z"}]
    log = _stream_log(tmp_path, lines)
    texts = [t for t, _ in log]
    idx = {p: next(i for i, t in enumerate(texts) if t.startswith(p)) for p in
           ("Cycle 1 done", "Cycle 2 · reasoning", "Cycle 2 done", "Writing the design dossier", "Goal achieved")}
    assert idx["Cycle 1 done"] < idx["Cycle 2 · reasoning"]
    assert idx["Cycle 2 done"] < idx["Writing the design dossier"] < idx["Goal achieved"]  # also before the terminal frames
    stamps = [ts for _, ts in log]
    assert stamps == sorted(stamps), log  # the visible timeline never goes backwards
    # v1.6: the DIAGNOSE_SIM_BOTTLENECK state announces cycle 2, so cycle 1's own last event is the one before it
    assert dict(log)[texts[idx["Cycle 1 done"]]] == "2026-12-18T10:00:01Z"
