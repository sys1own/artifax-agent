"""Rooted dimensional quantities end to end: exact Q^7 units, interval certification and sealed verdicts."""
from __future__ import annotations

import asyncio
import os
import pathlib
import tempfile
from unittest import mock

import pytest

from tests.audit.authored import _call, claim, core, eq, q
from tests.audit.harness import ReplayCaller

PROMPT = ("A spring of stiffness $k \\in [1, 10]\\ \\text{{N/m}}$ carries a mass $m = 0.5\\ \\text{{kg}}$. The natural angular frequency is "
          "$\\omega = \\sqrt{{k/m}}$. Is it true that $\\omega < {bound}\\ \\text{{s}}^{{-1}}$ for every stiffness in that range?")


def _core(bound: str) -> dict:
    return core(
        scientific_domain="PHYSICS_THERMO", problem_summary="Natural frequency of a spring-mass system", archetype_hint="PARAM_SWEEP",
        quantities=[q("k", "N/m", "sweep_param", "", low="1", high="10"), q("m", "kg", "parameter", "0.5", sign="positive"),
                    q("omega", "1/s", "observable")],
        equations=[eq("freq", "algebraic_explicit", "omega", "sqrt(k / m)")],
        claims=[claim("omega", "<", bound, "$\\omega < " + bound + "\\ \\text{s}^{-1}$", "1/s")])


def _run(bound: str):
    from hypo_verify.research.pipeline import HypothesisPipeline

    async def go():
        calls = [_call("nl_stage1", None, "authored derivation"), _call("nl_stage2_core", _core(bound))]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"HYPO_NL_STAGE2": "core"}):
            for key in ("DEEPSEEK_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY", "HYPO_NL_API_KEY"):
                os.environ.pop(key, None)
            return await HypothesisPipeline(pathlib.Path(tmp), workspace_root=pathlib.Path(tmp),
                                            nl_caller=ReplayCaller({"calls": calls})).plan_and_run(PROMPT.format(bound=bound))

    return asyncio.run(go())


@pytest.mark.serial
def test_rooted_claim_is_certified_falsified_exactly_when_the_root_exceeds_the_bound():
    # omega ranges over [sqrt(2), sqrt(20)] = [1.414, 4.472]
    assert str(_run("3").epistemic_verdict).endswith("VERIFIED_FALSIFICATION")
    assert not str(_run("5").epistemic_verdict).endswith("VERIFIED_FALSIFICATION")  # true claim: never falsified
