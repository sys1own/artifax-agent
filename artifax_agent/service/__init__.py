"""Headless Layer-5 service package shared by CLI and Web (zero FastAPI/uvicorn imports)."""
from __future__ import annotations

ART = ".artifax"
DB_NAME = "workspace_state.sqlite"
LEDGER_NAME = "billing_ledger.jsonl"
LOCK_NAME = "run.lock"

__all__ = ["ART", "DB_NAME", "LEDGER_NAME", "LOCK_NAME"]
