"""Real sealed Falsum Vault bundles produced through the zero-token Mode B fast path (shared by M2-M5 tests)."""
from __future__ import annotations

import copy
from pathlib import Path

from artifax_agent.falsum_seam.client import FalsumSeam
from artifax_agent.schemas.falsum_envelope import FalsumOutcomeEnvelope


def inlet_form(threshold: str = "0.6") -> dict:
    return {"schema_version": "invar.form.sweep.v1", "problem_summary": "inlet total-pressure recovery",
            "scientific_domain": "PHYSICS_THERMO", "quantifier": "forall_domain",
            "parameters": [{"name": "a", "unit": "1", "value": "0.05"}],
            "searched": [{"name": "M0", "unit": "1", "low": "2.5", "high": "4.0"}],
            "formulas": [{"name": "pid", "unit": "1", "expr": "1 - a*(M0 - 1)^1.35"}],
            "extrema": [], "conditions": [{"lhs": "pid", "op": ">=", "rhs": threshold}], "claim_unit": "1",
            "source_quote": f"For every M0 in [2.5, 4.0], pid >= {threshold}"}


def combustor_form() -> dict:
    return {"schema_version": "invar.form.sweep.v1", "problem_summary": "combustor exit temperature",
            "scientific_domain": "PHYSICS_THERMO", "quantifier": "forall_domain",
            "parameters": [{"name": "q_f", "unit": "J/kg", "value": "1500000"},
                           {"name": "cp", "unit": "J/(kg*K)", "value": "1200"}],
            "searched": [{"name": "T2", "unit": "K", "low": "600", "high": "1200"}],
            "formulas": [{"name": "T4", "unit": "K", "expr": "T2 + q_f/cp"}],
            "extrema": [], "conditions": [{"lhs": "T4", "op": "<=", "rhs": "2500"}], "claim_unit": "K",
            "source_quote": "For every T2 in [600, 1200] K, T4 = T2 + q_f/cp <= 2500 K"}


def fixed_point_form() -> dict:
    return {"schema_version": "invar.form.fixed_point.v1", "problem_summary": "closure balance",
            "scientific_domain": "PHYSICS_THERMO", "parameters": [{"name": "k", "unit": "1", "value": "0.5"}],
            "searched": [{"name": "s", "unit": "1", "low": "0.2", "high": "0.4"}],
            "unknowns": [{"name": "u", "unit": "1", "low": "0", "high": "1"}],
            "balances": [{"unknown": "u", "kind": "zero_balance", "expr": "s + k*u - u"}],
            "formulas": [], "conditions": [{"lhs": "u", "op": ">=", "rhs": "0.3"}], "claim_unit": "1",
            "source_quote": "There is a stable equilibrium u in [0, 1] with u >= 0.3"}


def certify(workspace: Path, form: dict) -> FalsumOutcomeEnvelope:
    return FalsumSeam(workspace).invoke(mode="MODE_B_STRUCTURED", target_form=copy.deepcopy(form))
