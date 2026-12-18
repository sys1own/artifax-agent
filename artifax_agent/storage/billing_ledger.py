"""Append-only, fsync-per-record JSONL billing ledger with a BLAKE3 hash chain.

Each line carries `prev` (hash of the previous line) so truncation or edits are detectable; the tail hash is bound
into the run checkpoint manifest (tag 0x16).
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, Iterator

import blake3

_GENESIS = "0" * 64
_LOCK = threading.Lock()


def _line_hash(line: str) -> str:
    return blake3.blake3(b"artifax:billing:v1:" + line.encode("utf-8")).hexdigest()


class BillingLedger:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def tail_hash(self) -> str:
        last = _GENESIS
        if self.path.is_file():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    last = _line_hash(line)
        return last

    def append_fsync(self, record: dict[str, Any]) -> str:
        """Append one record and fsync it before returning; returns the new tail hash."""
        with _LOCK:
            body = dict(record)
            body["prev"] = self.tail_hash()
            line = json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False)
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(fd, (line + "\n").encode("utf-8"))
                os.fsync(fd)
            finally:
                os.close(fd)
            return _line_hash(line)

    def records(self) -> Iterator[dict[str, Any]]:
        if not self.path.is_file():
            return
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                yield json.loads(line)

    def verify_chain(self) -> tuple[bool, str]:
        prev = _GENESIS
        if not self.path.is_file():
            return True, prev
        for number, line in enumerate(self.path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            rec = json.loads(line)
            if rec.get("prev") != prev:
                return False, f"chain broken at line {number}"
            prev = _line_hash(line)
        return True, prev
