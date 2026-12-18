"""Shared offline fixtures for artifax-agent tests (zero network, zero live tokens)."""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Callable

import httpx

from artifax_agent.governance.budget_governor import BudgetGovernor
from artifax_agent.schemas.budget import BudgetLimits, ModelPricingRate
from artifax_agent.storage.billing_ledger import BillingLedger
from artifax_agent.storage.state_db import StateDB

MOCK_PRICING = {
    "mock-pro": ModelPricingRate(model_id="mock-pro", input_usd_per_1m=2.0, output_usd_per_1m=8.0),
    "mock-flash": ModelPricingRate(model_id="mock-flash", input_usd_per_1m=0.3, output_usd_per_1m=1.2),
}
TIER_OVERRIDES = {"fast": "mock-flash", "reasoning": "mock-pro"}


def make_governor(root: Path, limits: BudgetLimits | None = None, run_id: str = "run_test",
                  pricing: dict | None = None) -> BudgetGovernor:
    art = Path(root) / ".artifax"
    db = StateDB(art / "workspace_state.sqlite")
    return BudgetGovernor(db, BillingLedger(art / "billing_ledger.jsonl"), run_id, limits or BudgetLimits(),
                          pricing or MOCK_PRICING)


class MockProvider:
    """OpenAI-compatible chat endpoint served by httpx.MockTransport; counts every request that reaches the wire."""

    def __init__(self, responder: Callable[[dict[str, Any]], str], prompt_tokens: int = 900,
                 completion_tokens: int = 300) -> None:
        self.responder = responder
        self.requests: list[dict[str, Any]] = []
        self.prompt_tokens, self.completion_tokens = prompt_tokens, completion_tokens
        self._lock = threading.Lock()

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        with self._lock:
            self.requests.append(body)
        content = self.responder(body)
        return httpx.Response(200, json={
            "id": "mock", "model": body.get("model"),
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": self.prompt_tokens, "completion_tokens": self.completion_tokens,
                      "total_tokens": self.prompt_tokens + self.completion_tokens}})

    def install(self, monkeypatch) -> None:
        """Route every httpx.Client created by the Falsum/artifax chat clients to this mock transport."""
        import hypo_verify.llm.clients as clients

        real_client = httpx.Client
        transport = httpx.MockTransport(self.handler)

        def factory(*args, **kwargs):
            kwargs["transport"] = transport
            return real_client(*args, **kwargs)

        monkeypatch.setattr(clients.httpx, "Client", factory)
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
