"""Typed seam that invokes embedded Falsum Mode A / Mode B under the shared BudgetGovernor (Layer 2).

Layer rule: this module never imports `governance` (Layer 3); the governor is injected as a duck-typed budget hook.
"""
from __future__ import annotations

import contextlib
import re
from pathlib import Path
from typing import Any, Protocol

from hypo_verify.api import embedded

from ..schemas.falsum_envelope import FalsumOutcomeEnvelope, GroundingContext
from .envelope import to_envelope


class FalsumSeamProtocol(Protocol):
    def invoke(self, *, mode: str, target_form: dict[str, Any] | None, nl_brief: str | None, target_id: str | None,
               grounding: GroundingContext | None, cycle_id: int) -> FalsumOutcomeEnvelope: ...


_THOUSANDS = re.compile(r"(?<![\d.,])\d{1,3}(?:,\d{3})+(?!\d|\.\d|,\d)")


def normalize_thousands(text: str) -> str:
    """Defense layer 1 of the v1.1 thousands-separator fix: `10,000` -> `10000` in prose handed to Falsum Mode A.

    Only digit groups of exactly three after a 1-3 digit head are collapsed; decimal commas, `1,0000`, `2.5,000`
    and short lists such as `1,2,3` are left byte-identical. The numeric value is never changed, only its spelling.
    """
    return _THOUSANDS.sub(lambda m: m.group(0).replace(",", ""), text)


MODE_A_FALLBACK_MAX_TOKENS = 22_000


class FalsumSeam:
    """Real embedded Falsum. `budget_hook` is the run's BudgetGovernor (must offer reserve/reconcile)."""

    def __init__(self, workspace_root: Path, *, budget_hook: Any = None, nl_caller: Any = None, provider: str | None = None,
                 api_key: str | None = None, tier_overrides: dict[str, str] | None = None,
                 enable_literature: bool = False, max_wall_clock_s: float = 180.0,
                 mode_a_max_tokens: int = MODE_A_FALLBACK_MAX_TOKENS) -> None:
        self.workspace_root = Path(workspace_root)
        self.budget_hook = budget_hook
        self.nl_caller = nl_caller
        self.provider, self.api_key, self.tier_overrides = provider, api_key, tier_overrides
        self.enable_literature = enable_literature
        self.max_wall_clock_s = max_wall_clock_s
        self.mode_a_max_tokens = int(mode_a_max_tokens)

    def invoke(self, *, mode: str, target_form: dict[str, Any] | None = None, nl_brief: str | None = None,
               target_id: str | None = None, grounding: GroundingContext | None = None,
               cycle_id: int = 0) -> FalsumOutcomeEnvelope:
        annotations = grounding.model_dump(mode="json") if grounding is not None else None
        if hasattr(self.budget_hook, "falsum_invocation"):
            try:
                scope_cm = self.budget_hook.falsum_invocation(
                    max_tokens=self.mode_a_max_tokens if mode == "MODE_A_NL" else None
                )
            except TypeError:
                scope_cm = self.budget_hook.falsum_invocation()
        else:
            scope_cm = contextlib.nullcontext()
        with scope_cm:
            if mode == "MODE_B_STRUCTURED":
                if target_form is None:
                    raise ValueError("Mode B requires a structured target form")
                raw = embedded.run_structured_fastpath(
                    target_form, workspace_root=self.workspace_root, grounding_annotations=annotations,
                    budget_hook=self.budget_hook, max_wall_clock_s=self.max_wall_clock_s, cycle_id=cycle_id)
            elif mode == "MODE_A_NL":
                if not nl_brief:
                    raise ValueError("Mode A requires a natural-language brief")
                raw = embedded.run_discovery_nl(
                    normalize_thousands(nl_brief), target_id, workspace_root=self.workspace_root, grounding_annotations=annotations,
                    budget_hook=self.budget_hook, nl_caller=self.nl_caller, provider=self.provider, api_key=self.api_key,
                    tier_overrides=self.tier_overrides, enable_literature=self.enable_literature,
                    max_wall_clock_s=self.max_wall_clock_s, cycle_id=cycle_id)
            else:
                raise ValueError(f"unknown Falsum mode {mode!r}")
        return to_envelope(raw)
