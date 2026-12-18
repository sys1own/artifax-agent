"""Picklable worker factories for the killable wall-clock preemption tests."""
from __future__ import annotations

import subprocess
import sys
import time


class SlowWorker:
    def sleep_forever(self, *_args) -> None:
        # Spawn a grandchild that sleeps as well so Job Object / process-group cleanup is exercised.
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            time.sleep(60.0)
        finally:
            proc.kill()


class EchoWorker:
    def echo(self, value: int, delay: float) -> int:
        time.sleep(delay)
        return value
