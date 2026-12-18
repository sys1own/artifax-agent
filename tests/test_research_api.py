"""Research Agent API endpoints: plan, action, stream, status."""

from __future__ import annotations

import time

import pytest



@pytest.fixture(autouse=True)
def _hermetic_llm_env(monkeypatch):
    """Unit tests must never call a live LLM, even when the shell exports keys."""
    from hypo_verify.config import GENERIC_KEY_ENV, PROVIDER_KEY_ENVS
    for name in set(PROVIDER_KEY_ENVS.values()) | {GENERIC_KEY_ENV}:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HYPO_RESEARCH_SEARCH_LIVE", "0")




_BLUEPRINT = {
    "blueprint_id": "bp_api", "title": "API wiring blueprint", "falsifiable_hypothesis": "x stays positive",
    "search_queries": ["q"],
    "contracts": [{"contract_id": "c1", "target_backend": "cpp", "timeout_seconds": 30.0,
                   "invariants": [{"variable_name": "x", "assertion": "telemetry['final_max'] > 0.0"}]}],
    "code_template": "def simulation_step(buf, dt):\n    buf.data[0] = buf.data[0]\n",
}
















def test_broadcaster_delivers_research_events(tmp_path):
    """Integration: approve a plan and collect events from the broadcaster."""
    import queue as queue_mod

    from hypo_verify.research.broadcaster import ResearchEventBroadcaster, ResearchRunManager
    from hypo_verify.schemas.research import ResearchBlueprint

    broadcaster = ResearchEventBroadcaster()
    manager = ResearchRunManager(tmp_path, broadcaster, llm_planner=None)
    blueprint = ResearchBlueprint.model_validate({
        "blueprint_id": "bp_stream", "title": "Stream test blueprint",
        "falsifiable_hypothesis": "H", "search_queries": ["q"],
        "contracts": [{
            "contract_id": "c1", "target_backend": "cpp", "timeout_seconds": 30.0,
            "invariants": [{"variable_name": "x", "assertion": "telemetry['final_max'] > 0.0"}],
        }],
        "code_template": (
            "def simulation_step(buf, dt):\n"
            "    for i in range(buf.size):\n"
            "        buf.data[i] = buf.data[i] - 0.1 * buf.data[i] * dt\n"
        ),
        "max_feedback_rounds": 1,
    })
    manager.request_plan(blueprint)
    q = broadcaster.subscribe()
    assert manager.approve()
    events = []
    deadline = time.time() + 30
    while time.time() < deadline and len(events) < 8:
        try:
            events.append(q.get(timeout=2.0))
        except queue_mod.Empty:
            pass
    manager.abort()
    channels = {e.get("channel") for e in events}
    assert {"search_log", "activity_log", "accelerator_log"} <= channels
