"""UPG-001 (BUG-001, 016, 023; NF-22) tests: run-scoped event publishing & async_plan=true."""
from __future__ import annotations

import json
import pytest

from hypo_verify.research.broadcaster import (
    ResearchEventBroadcaster,
)


def test_broadcaster_requires_keyword_run_uid_and_isolates_scopes():
    b = ResearchEventBroadcaster()
    with pytest.raises(TypeError):
        b.publish("accelerator_log", "ping", {})  # type: ignore[call-arg]
    with pytest.raises(ValueError, match="RUN_UID_REQUIRED"):
        b.publish("accelerator_log", "ping", {}, run_uid="")

    b.begin_run("r1")
    b.begin_run("r2")
    assert b.get_run_history("r1") == []

    b.publish("accelerator_log", "step", {"n": 1}, run_uid="r1")
    b.publish("accelerator_log", "step", {"n": 2}, run_uid="r2")
    b.publish("goi_stream", "ingest", {"mode": "research"}, run_uid="r3")

    q1 = b.subscribe(run_uid="r1")
    ev1 = []
    while not q1.empty():
        ev1.append(q1.get_nowait())
    assert len(ev1) == 1
    assert ev1[0]["run_uid"] == "r1"
    assert ev1[0]["scope"] == "research:r1"
    assert ev1[0]["n"] == 1

    # Firehose sees all 3 ordered by seq
    qf = b.subscribe(run_uid=None)
    evf = []
    while not qf.empty():
        evf.append(qf.get_nowait())
    assert len(evf) == 3
    assert [e["scope"] for e in evf] == ["research:r1", "research:r2", "research:r3"]


def test_late_subscriber_gets_verbatim_terminal_payload_nf22():
    b = ResearchEventBroadcaster()
    b.begin_run("r_term")
    b.publish_terminal(
        "r_term",
        status="NEEDS_CLARIFICATION",
        epistemic_verdict="NEEDS_CLARIFICATION",
        stage="Feasibility",
        extra={"questions": ["What is the boundary condition?"]},
    )
    term = b.terminal_payload("r_term")
    assert term is not None
    assert term["epistemic_verdict"] == "NEEDS_CLARIFICATION"
    assert term["questions"] == ["What is the boundary condition?"]
    # Second terminal is suppressed (exactly-once)
    assert b.publish_terminal("r_term", status="FAILED", epistemic_verdict="INCONCLUSIVE_UNVERIFIED") is None




