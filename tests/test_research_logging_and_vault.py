"""Research Agent live activity logging, resilient vault checkpointing and
error diagnostics (hermetic — mocked bridge/search, no live LLM calls)."""

from __future__ import annotations

import json
from typing import Any, Dict, List, Tuple

import pytest

from hypo_verify.research.pipeline import HypothesisPipeline
from hypo_verify.research.vault import ResearchVaultManager
from hypo_verify.schemas.research import (
    InvariantConstraint, ResearchBlueprint, VerificationContract,
)

STAGE1 = '''
import math

def energy(x, v):
    return 0.5 * (x * x + v * v)

def simulation_step(buf, dt):
    x = buf.data[0]
    v = buf.data[1]
    buf.data[0] = x + dt * v
    buf.data[1] = v - dt * x
'''

class _FakeHit:
    def __init__(self, title: str) -> None:
        self.source = "arxiv"
        self.title = title
        self.year = 2024
        self.url = "https://arxiv.org/abs/2401.00001"
        self.summary = "KdV soliton scaling with c = 2A; constants extracted."


class _FakeSearch:
    """Hermetic literature client (no network)."""

    def search(self, q: str, limit: int = 3) -> List[_FakeHit]:
        return [_FakeHit(f"Paper about {q}"), _FakeHit(f"Survey on {q}")][:limit]


def _contract(cid: str = "c1") -> VerificationContract:
    return VerificationContract(
        contract_id=cid, target_backend="cpp", timeout_seconds=30.0,
        invariants=[InvariantConstraint(
            variable_name="bounded",
            assertion="telemetry['final_max'] < 1e6")],
        max_memory_mb=1024, initial_state=[1.0, 0.0], dt=0.01, steps=200)


def _blueprint() -> ResearchBlueprint:
    return ResearchBlueprint(
        blueprint_id="bp_log", title="Oscillator research",
        falsifiable_hypothesis="H", search_queries=["nonlinear oscillator damping"],
        contracts=[_contract()], code_template=STAGE1, max_feedback_rounds=2)


def _fake_run(python_code: str, initial_state: List[float], dt: float, steps: int,
              entry: str = "execute_step", timeout_seconds: float = 30.0,
              max_memory_mb: int = 1024, **kwargs: Any) -> Dict[str, Any]:
    """Deterministic stand-in for IsolatedKernelRunner.run_python (no child process)."""
    return {"state": [0.5, 0.0], "steps": steps, "execution_time_ms": 0.5,
            "run_ms": 1.0, "finite": True, "bundle_hash": "ab" * 32,
            "trace_min": [0.5, 0.0], "trace_max": [1.0, 0.0],
            "diag": [float(steps), float(steps), 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]}


def _collect_events() -> Tuple[List[Tuple[str, Dict[str, Any]]], Any]:
    events: List[Tuple[str, Dict[str, Any]]] = []

    async def cb(channel: str, payload: Dict[str, Any]) -> None:
        events.append((channel, payload))

    return events, cb


def _activity_stages(events) -> List[str]:
    return [p["stage"] for ch, p in events
            if ch == "activity_log" and p.get("event") == "activity"]


def _activity_messages(events) -> List[str]:
    return [p.get("message", "") for ch, p in events
            if ch == "activity_log" and p.get("event") == "activity"]


# -- Test 1: full live activity stream + stepper transitions --------------------

@pytest.mark.asyncio
async def test_full_activity_stream_and_stepper_progress(tmp_path):
    events, cb = _collect_events()
    machine = HypothesisPipeline(tmp_path, progress_cb=cb, search_client=_FakeSearch())
    machine.bridge.run_python = _fake_run  # hermetic: no child process
    state = await machine.run(_blueprint())

    assert state.status == "VERIFIED"

    stages = _activity_stages(events)
    for expected in ("FEASIBILITY", "INGEST", "STAGE_1_EXEC", "REPORT", "VAULT"):
        assert expected in stages, f"missing activity stage {expected}: {stages}"
    order = [stages.index(s) for s in ("FEASIBILITY", "INGEST", "STAGE_1_EXEC", "REPORT")]
    assert order == sorted(order)

    messages = _activity_messages(events)
    joined = "\n".join(messages)
    assert "Querying multi-channel literature for 'nonlinear oscillator damping'" in joined
    assert "Ingested 2 sources" in joined
    assert "Sandbox execution complete" in joined
    assert "Synthesized report" in joined
    assert "Archived run `bp_log` to the Research Vault" in joined

    # Terminal completion event carries the report.
    completed = [p for ch, p in events
                 if ch == "accelerator_log" and p.get("event") == "research_completed"]
    assert completed and completed[-1]["status"] == "VERIFIED"
    assert "# Quantitative Research Report" in completed[-1]["report"]


# -- Test 2: execution exception -> research_failed + vaulted failure ------------



# -- Test 3: vault storage layout + clean software file tree --------------------

