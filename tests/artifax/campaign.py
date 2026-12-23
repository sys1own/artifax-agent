"""Shared offline campaign scaffolding: Mode B sweep forms and a scripted two-tier mock LLM."""
from __future__ import annotations

import json
import re
from pathlib import Path

from tests.artifax.helpers import MockProvider


def sweep(summary, params, searched, formulas, conds, unit):
    return {"schema_version": "invar.form.sweep.v1", "problem_summary": summary, "scientific_domain": "PHYSICS_THERMO",
            "quantifier": "forall_domain", "parameters": [{"name": n, "unit": u, "value": v} for n, u, v in params],
            "searched": [{"name": n, "unit": u, "low": lo, "high": hi} for n, u, lo, hi in searched],
            "formulas": [{"name": n, "unit": u, "expr": e} for n, u, e in formulas], "extrema": [],
            "conditions": [{"lhs": a, "op": o, "rhs": r} for a, o, r in conds], "claim_unit": unit,
            "source_quote": "For every " + ", ".join(f"{n} in [{lo}, {hi}]" for n, u, lo, hi in searched) + ", "
                            + " and ".join(f"{a} {o} {r}" for a, o, r in conds)}


class ScriptedLLM:
    """mock-pro answers in prose only; mock-flash translates by popping the scripted structured decision."""

    def __init__(self, script, draft):
        self.script = list(script)
        self.draft = draft
        self.steps: list[str] = []
        self.pro_requests: list[dict] = []

    def __call__(self, body):
        user = next(m["content"] for m in reversed(body["messages"]) if m["role"] == "user")
        if body["model"] == "mock-pro":
            assert "response_format" not in body and "tools" not in body
            self.pro_requests.append(body)
            return "Engineering assessment in prose: proceed with the next certified physical law for the top bottleneck."
        schema = re.search(r"TARGET SCHEMA (\w+)", user).group(1)
        inv = json.loads(re.search(r"VALID INVENTORY\n(.*?)\n\nTARGET SCHEMA", user, re.S).group(1))
        self.steps.append(schema)
        if schema == "TaskSpecDraft":
            return json.dumps(self.draft)
        if schema == "HypothesisProposal":
            p = dict(self.script.pop(0))
            prefer = p.pop("_prefer")
            ids = inv["bottleneck_ids"]
            p["addresses_bottleneck_id"] = next((i for i in ids if i.startswith(prefer)), ids[0])
            return json.dumps(p)
        if schema == "FeasibilityAssessment":
            return json.dumps({"suspected_infeasible": True, "conflicting_constraint_ids": [],
                               "proposed_infeasibility_target_form": None, "rationale": "scripted"})
        if schema == "AssumptionReconciliation":
            return json.dumps({"action": "SUPERSEDE_OLD", "conflicting_old_component_id":
                               inv["conflicting_old_component_ids"][0],
                               "physical_justification": "variable cp captures dissociation at high phi"})
        raise AssertionError(f"unexpected translation {schema}")


def setup_campaign(tmp_path: Path, monkeypatch, script, draft):
    for k in ("HYPO_LLM_TIER_REASONING", "HYPO_LLM_TIER_FAST"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ARTIFAX_LLM_PROVIDER", "openai")
    monkeypatch.setenv("ARTIFAX_LLM_TIER_REASONING", "mock-pro")
    monkeypatch.setenv("ARTIFAX_LLM_TIER_FAST", "mock-flash")
    pricing = tmp_path / "pricing.json"
    pricing.write_text(json.dumps({"mock-pro": {"input_usd_per_1m": 2.0, "output_usd_per_1m": 8.0},
                                   "mock-flash": {"input_usd_per_1m": 0.3, "output_usd_per_1m": 1.2}}),
                       encoding="utf-8")
    monkeypatch.setenv("ARTIFAX_PRICING_FILE", str(pricing))
    llm = ScriptedLLM(script, draft)
    mock = MockProvider(llm, prompt_tokens=1500, completion_tokens=350)
    mock.install(monkeypatch)
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws, llm, mock
