"""Phase 1 regression tests (ARCH-003): the Z3 actor is lock-free and deadline-bounded.

The legacy builder-ingest and build wall-clock cases belonged to the dropped Builder; wall-clock preemption of a
worker process is covered by ``test_killable_steps.py`` and per-kernel limits by ``test_runtime_isolation.py``.
"""
from __future__ import annotations

import time

import pytest

from hypo_verify.runtime.isolation import (
    SolverTimeoutError,
    Z3_GLOBAL_LOCK,
    run_on_z3_thread,
)


def test_z3_lock_inversion_assertion_and_timeout():
    """Submitting to the Z3 actor while holding Z3_GLOBAL_LOCK raises; an expired deadline raises SOLVER_TIMEOUT."""
    with Z3_GLOBAL_LOCK:
        with pytest.raises(RuntimeError, match="Z3_LOCK_INVERSION"):
            run_on_z3_thread(lambda: 42)

    # Normal lock-free call succeeds
    assert run_on_z3_thread(lambda: 42) == 42

    # Deadline expiry raises SolverTimeoutError
    with pytest.raises(SolverTimeoutError, match="SOLVER_TIMEOUT"):
        run_on_z3_thread(lambda: time.sleep(0.3), deadline=time.monotonic() + 0.02)
    # Drain the worker before exiting
    assert run_on_z3_thread(lambda: 7) == 7
