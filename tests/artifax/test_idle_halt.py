"""A front that can not be certified must not repeat idle cycles until the cycle cap."""
from __future__ import annotations

from artifax_agent.control.termination import TerminationState, evaluate_termination
from tests.artifax.synth import task as synth_task

TASK = synth_task({"x": (0.0, 1.0)}, {"a": ("y", "MAXIMIZE", 0.0), "b": ("z", "MINIMIZE", 0.0)}, {"cap": ("y", "<=", 0.9)})


def _state(idle: int, **kw) -> TerminationState:
    front = [{"objectives": {"a": 0.5, "b": 0.1}}]
    base = dict(task=TASK, closure_complete=True, front=front, idle_cycles=idle, hv_history=[1.0] * 9,
                hv_ref_valid=True, anchors_polished=True, endpoint_verified=False)
    base.update(kw)
    return TerminationState(**base)


def test_idle_cycles_end_uncertified_with_the_reason():
    verdict, reason = evaluate_termination(_state(9))
    assert verdict == "STALLED_CIRCUIT_BREAKER" and "uncertified" in reason and "extreme points" in reason
    assert evaluate_termination(_state(2))[0] is None


def test_a_sound_converged_front_still_certifies_however_long_it_waited():
    assert evaluate_termination(_state(9, endpoint_verified=True))[0] == "PARETO_CONVERGED_CERTIFIED"
