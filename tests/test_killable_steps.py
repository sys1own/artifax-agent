"""UPG-018 (BUG-030, NF-16) tests: killable StepWorker and picklable default_emitters."""
from __future__ import annotations

import pickle
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from hypo_verify.runtime.killable import StepTimeout, StepWorker, is_pid_alive


def test_step_worker_returns_each_concurrent_call_its_own_response():
    worker = StepWorker("tests._slow_workers:EchoWorker")
    try:
        worker.warm()
        with ThreadPoolExecutor(max_workers=8) as callers:
            futures = [
                callers.submit(worker.run, "echo", pickle.dumps(((i, 0.01), {})), 10.0)
                for i in range(32)
            ]
            assert [pickle.loads(future.result()) for future in futures] == list(range(32))
    finally:
        worker.close()


@pytest.mark.serial
@pytest.mark.timeout(60)
def test_step_worker_kills_sleeping_process_on_timeout():
    worker = StepWorker("tests._slow_workers:SlowWorker")
    try:
        worker.warm(timeout_s=30.0)
        pid = worker.pid
        assert pid is not None and is_pid_alive(pid)
        t0 = time.monotonic()
        with pytest.raises(StepTimeout):
            worker.run("sleep_forever", pickle.dumps((((), ), {})), timeout_s=1.0)
        elapsed = time.monotonic() - t0
        assert elapsed < 8.0
        assert not is_pid_alive(pid)
    finally:
        worker.close()
