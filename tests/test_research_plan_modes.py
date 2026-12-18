"""Plan/Direct modes, fallback eradication, schema-drift coercion, observables."""

from __future__ import annotations

import pytest

from hypo_verify.research.expert_prompt import generate_expert_research_prompt
from hypo_verify.research.feasibility import _extract_json
from hypo_verify.research.report import build_research_report, extract_observables
from hypo_verify.schemas.research import ResearchBlueprint


# -- JSON extraction / think blocks -------------------------------------------

def test_extract_json_strips_think_blocks_and_fences():
    text = "<think>reasoning about the problem...</think>\n```json\n{\"a\": 1}\n```"
    assert _extract_json(text) == {"a": 1}


def test_extract_json_plain_object():
    assert _extract_json('prefix {"b": [1, 2]} suffix') == {"b": [1, 2]}


# -- schema-drift coercion ------------------------------------------------------



# -- combined feasibility + blueprint (single call) ----------------------------

_COMBINED_JSON = (
    "<think>deep reasoning</think>"
    '{"feasibility": {"verdict": "REFORMULATED_SURROGATE",'
    ' "rationale": "0D energy balance surrogate",'
    ' "violated_boundary": "",'
    ' "reformulation": "0D radiative equilibrium: sigma T^4 = absorbed flux"},'
    ' "blueprint": {"blueprint_id": "bp-combined", "title": "Thermal",'
    ' "falsifiable_hypothesis": "T rises monotonically",'
    ' "search_queries": ["q1"],'
    ' "contracts": [{"contract_id": "c1", "target_backend": "cpp",'
    '   "initial_state": [300.0], "dt": 0.01, "steps": 10,'
    '   "invariants": [{"variable_name": "T", "assertion": "T > 0", "tolerance": 1e-6}]}],'
    ' "code_template": "def simulation_step(buf, ctx):\\n    return None\\n",'
    ' "variable_map": {"temperature_K": 0}}}'
)












# -- expert prompt (Plan Mode) ---------------------------------------------------

_EXPERT_JSON = (
    '{"feasibility": {"verdict": "REFORMULATED_SURROGATE",'
    ' "rationale": "surrogate needed", "violated_boundary": "",'
    ' "reformulation": "0D ISM drag balance"},'
    ' "expert_prompt": "# Expert Deep Research Prompt\\n\\n'
    '## 1. Objective & Quantitative Targets\\nCompute B in Tesla."}'
)


@pytest.mark.asyncio
async def test_generate_expert_research_prompt():
    async def llm(prompt: str):
        assert "ResearchBlueprint JSON" in prompt or "expert_prompt" in prompt
        return _EXPERT_JSON

    out = await generate_expert_research_prompt("0.25c spacecraft shield", llm_complete=llm)
    assert out["feasibility"].verdict == "REFORMULATED_SURROGATE"
    assert "Objective & Quantitative Targets" in out["expert_prompt"]
    assert out["source"] == "llm"


@pytest.mark.asyncio
async def test_generate_expert_research_prompt_refused():
    # Offline (no LLM): heuristic refusal triggers with assessed_by='heuristic_offline'.
    out_offline = await generate_expert_research_prompt(
        "COP = 1.25 heat pump", llm_complete=None)
    assert out_offline["expert_prompt"] == ""
    assert out_offline["feasibility"].verdict.startswith("REFUSED")
    assert out_offline["feasibility"].assessed_by == "heuristic_offline"

    # Online (LLM configured): heuristic is passed as an advisory hint to the LLM interpreter.
    seen = []

    async def llm(prompt: str):
        seen.append(prompt)
        return (
            '{"feasibility": {"verdict": "REFUSED_IMPOSSIBLE", '
            '"rationale": "Over-unity claim", '
            '"violated_boundary": "thermodynamics", "reformulation": "compute Carnot COP"}, '
            '"expert_prompt": ""}'
        )

    out_online = await generate_expert_research_prompt(
        "COP = 1.25 heat pump", llm_complete=llm)
    assert len(seen) == 1
    assert "ADVISORY HEURISTIC PRE-CHECK" in seen[0]
    assert out_online["expert_prompt"] == ""
    assert out_online["feasibility"].verdict.startswith("REFUSED")


# -- observables + quantitative report -------------------------------------------

def _fake_result(contract_id, stage, telemetry, status="VERIFIED"):
    from hypo_verify.schemas.research import SimulationResult
    return SimulationResult(
        blueprint_id="bp-report", contract_id=contract_id, status=status,
        execution_time_ms=12.5, telemetry=telemetry, bundle_hash="ab" * 32,
        stage=stage)


def test_extract_observables_from_variable_map():
    results = [
        _fake_result("c1", 1, {"obs_drag_force_newtons": 1.5e-3, "final_l2": 0.1}),
        _fake_result("c2", 2, {"obs_drag_force_newtons": 2.5e-3, "obs_shield_mass_tons": 850.0}),
    ]
    obs = extract_observables({"drag_force_newtons": 3, "shield_mass_tons": 4,
                               "missing_metric": 9}, results)
    assert obs["drag_force_newtons"]["value"] == 2.5e-3  # later stage wins
    assert obs["drag_force_newtons"]["stage"] == 2
    assert obs["shield_mass_tons"]["value"] == 850.0
    assert "missing_metric" not in obs


def test_build_research_report_contains_quantities():
    from hypo_verify.research.pipeline import ResearchRunState
    from hypo_verify.schemas.research import (
        FeasibilityAssessment, StageTelemetry,
    )
    bp = ResearchBlueprint(
        blueprint_id="bp-report", title="0.25c shield", falsifiable_hypothesis="H",
        search_queries=["q"],
        contracts=[{
            "contract_id": "c1", "target_backend": "cpp", "initial_state": [1.0],
            "dt": 0.01, "steps": 10,
            "invariants": [{"variable_name": "x", "assertion": "x > 0", "tolerance": 1e-6}],
        }],
        code_template="def simulation_step(buf, ctx):\n    return None\n",
        variable_map={"magnetic_field_B_tesla": 0},
        feasibility=FeasibilityAssessment(
            verdict="REFORMULATED_SURROGATE", rationale="0D surrogate",
            violated_boundary="", reformulation="gamma = 1/sqrt(1-beta^2)",
            assessed_by="llm"),
    )
    state = ResearchRunState(blueprint=bp)
    state.status = "VERIFIED"
    state.epistemic_verdict = "VERIFIED_DISCOVERY"
    state.results = [_fake_result("c1", 1, {
        "obs_magnetic_field_B_tesla": 0.042, "final_l2": 0.01})]
    bp.evolution_history = [StageTelemetry(
        stage=1, status="VERIFIED", bundle_hash="ab" * 32, note="ok")]
    report = build_research_report(state)
    assert "Verified Quantitative Research Report" in report
    assert "`magnetic_field_B_tesla`" in report
    assert "0.042" in report
    assert "REFORMULATED_SURROGATE" in report
    assert "0.25c shield" in report


# -- API endpoints ---------------------------------------------------------------

@pytest.fixture(autouse=True)
def _hermetic_llm_env(monkeypatch):
    from hypo_verify.config import GENERIC_KEY_ENV, PROVIDER_KEY_ENVS
    for name in set(PROVIDER_KEY_ENVS.values()) | {GENERIC_KEY_ENV}:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HYPO_RESEARCH_SEARCH_LIVE", "0")














# -- robust JSON extraction (Task: plan-prompt 502 fix) ---------------------------

def test_extract_json_trailing_prose_with_braces():
    text = 'Plan: {"a": 1} — note {"b": 2} appears only in prose afterwards.'
    assert _extract_json(text) == {"a": 1}


def test_extract_json_braces_inside_strings():
    text = '{"note": "use {curly} and \\"quoted\\" braces", "a": 1}'
    assert _extract_json(text) == {"note": 'use {curly} and "quoted" braces', "a": 1}


def test_extract_json_multiple_fences_first_wins():
    text = '```json\n{"a": 1}\n```\nprose\n```json\n{"b": 2}\n```'
    assert _extract_json(text) == {"a": 1}


def test_extract_json_think_block_json_ignored():
    text = '<think>{"secret": true}</think>\n{"a": 1}'
    assert _extract_json(text) == {"a": 1}


def test_extract_json_no_object_returns_none():
    assert _extract_json("just plain markdown, no json at all") is None
    assert _extract_json("") is None


# -- expert prompt Markdown fallback (never 502 on parse drift) -------------------

@pytest.mark.asyncio
async def test_expert_prompt_plain_markdown_fallback():
    async def llm(prompt: str):
        return ("# Expert Deep Research Prompt\n\n## 1. Objective & Quantitative Targets\n"
                "Compute the magnetic field in Tesla for the 0.25c spacecraft.")

    out = await generate_expert_research_prompt("0.25c spacecraft shield", llm_complete=llm)
    assert out["source"] == "llm_text"
    assert out["expert_prompt"].startswith("# Expert Deep Research Prompt")
    assert out["feasibility"].verdict == "OPTIMAL_DIRECT"


@pytest.mark.asyncio
async def test_expert_prompt_fenced_markdown_fallback_unwraps():
    async def llm(prompt: str):
        return "```markdown\n# Expert Deep Research Prompt\n\nCompute drag in Newtons.\n```"

    out = await generate_expert_research_prompt("0.25c drag", llm_complete=llm)
    assert out["source"] == "llm_text"
    assert out["expert_prompt"].startswith("# Expert Deep Research Prompt")
    assert "```" not in out["expert_prompt"]


@pytest.mark.asyncio
async def test_expert_prompt_empty_response_still_raises():
    async def llm(prompt: str):
        return ""

    with pytest.raises(RuntimeError):
        await generate_expert_research_prompt("0.25c drag", llm_complete=llm)




# -- epistemic heuristic hardening ------------------------------------------------

def test_heuristic_no_false_refusal_on_scientific_phrasing():
    from hypo_verify.research.feasibility import _heuristic_verdict
    ok_prompts = [
        "ingest literature for Martian shock chemistry",
        "Analyze scaling constants and re-entry decelerations for the probe",
        "simulate Couette flow with eta = 1.2e-3 Pa.s",
        "historical atmospheric density data for Mars entry",
        "LU solver efficiency = 1.5 speedup over baseline",
        "quantify drag force; literature scaling constants from ISM papers",
    ]
    for prompt in ok_prompts:
        verdict = _heuristic_verdict(prompt).verdict
        assert not verdict.startswith("REFUSED"), f"{prompt!r} -> {verdict}"


def test_heuristic_still_refuses_true_impossibles():
    from hypo_verify.research.feasibility import _heuristic_verdict
    assert _heuristic_verdict(
        "closed-loop mechanical flywheel with COP = 1.25").verdict == "REFUSED_IMPOSSIBLE"
    assert _heuristic_verdict(
        "Design a perpetual motion heat pump with COP = 1.25").verdict == "REFUSED_IMPOSSIBLE"
    assert _heuristic_verdict(
        "19th-century Romantic literature caused modern trade unions"
    ).verdict == "REFUSED_UNSUITABLE"
    assert _heuristic_verdict(
        "literary criticism of Victorian novels").verdict == "REFUSED_UNSUITABLE"


# -- prior feasibility approval (Plan Mode -> execution) ---------------------------













