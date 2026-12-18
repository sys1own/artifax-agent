"""Zero-token offline regression tests locking every universal bug fixed during Live QA v1 (L0-L4)."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from artifax_agent.cli import build_parser, cmd_resume, draft_to_task_spec
from artifax_agent.composition.system_ir import (
    auto_wire,
    build_system_ir,
    extend_wiring,
    lock_task_spec,
    seal_component,
)
from artifax_agent.consistency.gate_l2_domain import output_expression
from artifax_agent.control.bottleneck import Bottleneck, rank_bottlenecks
from artifax_agent.control.fsm import ArtifaxFSM
from artifax_agent.control.llm_agent import OuterLLMAgent, TierConfig
from artifax_agent.schemas.budget import BudgetLimits, ModelPricingRate
from artifax_agent.schemas.falsum_envelope import FalsumOutcomeEnvelope, FalsumVerdict
from artifax_agent.schemas.llm_io import (
    ConstantDraft,
    ConstraintDraft,
    DesignVariableDraft,
    HypothesisProposal,
    ObjectiveDraft,
    TaskSpecDraft,
)
from artifax_agent.schemas.system_ir import (
    DESIGN_VAR,
    OBJECTIVE,
    ComponentProvenance,
    FidelityTier,
    PortSpec,
    ProgramKind,
    SlotRole,
)
from artifax_agent.schemas.task_spec import DesignVariableSpec, ObjectiveSpec, SystemConstraintSpec
from artifax_agent.sim.py_oracle import emit_oracle
from artifax_agent.storage.state_db import StateDB, utc_now
from hypo_verify.api import embedded
from hypo_verify.config import Tier
from hypo_verify.llm.clients import ChatLLMClient
from hypo_verify.llm.deepseek import DeepSeekChatClient
from hypo_verify.llm.nl_routing import resolve_nl_stage_route
from hypo_verify.llm.structured import call_structured_llm
from tests.artifax.helpers import make_governor


def _init_run_row(gov, run_id: str, *, fsm_state: str = "INIT", limits: BudgetLimits | None = None) -> None:
    lim = (limits or gov.limits).model_dump_json()
    with gov.db.begin_immediate() as cur:
        cur.execute(
            "INSERT INTO runs (run_id, task_lock_digest, task_spec_json, budget_limits_json, fsm_state, "
            "started_at_utc, updated_at_utc) VALUES (?,?,?,?,?,?,?)",
            (run_id, "0" * 64, "{}", lim, fsm_state, utc_now(), utc_now()),
        )


def test_outer_agent_routes_live_deepseek_to_deepseek_client_with_thinking_disabled(tmp_path, monkeypatch) -> None:
    """L0-1: OuterLLMAgent._client must use DeepSeekChatClient for live deepseek calls and pass thinking=False."""
    pricing = {
        "deepseek-v4-pro": ModelPricingRate(model_id="deepseek-v4-pro", input_usd_per_1m=1.32, output_usd_per_1m=3.96),
        "deepseek-flash": ModelPricingRate(model_id="deepseek-flash", input_usd_per_1m=0.30, output_usd_per_1m=1.20),
    }
    gov = make_governor(tmp_path, run_id="r_ds_client", pricing=pricing)
    _init_run_row(gov, "r_ds_client")
    tiers = TierConfig(provider="deepseek", reasoning_model="deepseek-v4-pro", fast_model="deepseek-flash",
                       api_key="sk-test-fake")
    agent = OuterLLMAgent(tiers, gov)
    client = agent._client("deepseek-v4-pro", Tier.REASONING, "reasoning", cycle_id=1)
    assert isinstance(client, DeepSeekChatClient)

    seen: dict[str, object] = {}

    def fake_generate(self, messages, temperature=0.2, max_tokens=4096, thinking=None, json_object=False, *,
                      extra_payload=None):
        seen["thinking"] = thinking
        seen["max_tokens"] = max_tokens
        rid = self.budget_hook.reserve(scope="OUTER_AGENT", cycle_id=1, model_id=self.model,
                                       prompt_tokens_est=100, max_output_tokens=max_tokens)
        self.budget_hook.reconcile(rid, actual_input_tokens=100, actual_output_tokens=50, status="COMMITTED")
        self._last_response = SimpleNamespace(input_tokens=100, output_tokens=50, content="Prose conclusion.")
        return "Prose conclusion."

    monkeypatch.setattr(DeepSeekChatClient, "generate", fake_generate)
    art = agent.reason("INIT_LOCK", "Test brief.", cycle_id=0)
    assert art.text == "Prose conclusion."
    assert seen["thinking"] is False
    assert seen["max_tokens"] == 4096


def test_call_structured_llm_deepseek_with_chat_client_does_not_raise_typeerror() -> None:
    """L0-1: Injecting a plain ChatLLMClient for provider='deepseek' must not crash with TypeError on thinking=."""
    seen_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(body)
        return httpx.Response(200, json={
            "choices": [{"message": {"content": json.dumps({"ok": True})}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 10},
        })

    client = ChatLLMClient(provider="deepseek", model="deepseek-flash", api_key="sk-test",
                           transport=httpx.MockTransport(handler))
    res = call_structured_llm(
        stage="artifax_outer_translate",
        messages=[{"role": "system", "content": "Return json."}, {"role": "user", "content": "hi"}],
        schema={"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]},
        schema_name="Ping",
        provider="deepseek",
        api_key="sk-test",
        tier_overrides={"fast": "deepseek-flash"},
        injected_client=client,
    )
    assert res.ok and res.parsed == {"ok": True}
    assert seen_bodies and "extra_body" not in seen_bodies[0]


def test_embedded_run_discovery_nl_resolves_api_key_from_env(tmp_path, monkeypatch) -> None:
    """L1-1: embedded.run_discovery_nl must resolve api_key from PROVIDER_KEY_ENVS when omitted."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-env-resolved-key")
    captured: dict[str, object] = {}

    def fake_build_nl_caller(provider, api_key, *, tier_overrides=None, budget_hook=None):
        captured["provider"] = provider
        captured["api_key"] = api_key
        return object()

    def fake_execute(question, **kwargs):
        return {"verdict": "INCONCLUSIVE_UNVERIFIED", "vault_run_id": "v1", "vault_manifest_blake3": "0" * 64}

    monkeypatch.setattr(embedded, "build_nl_caller", fake_build_nl_caller)
    monkeypatch.setattr(embedded, "_execute", fake_execute)
    out = embedded.run_discovery_nl("x >= 0", None, workspace_root=tmp_path, provider="deepseek", api_key=None)
    assert out["verdict"] == "INCONCLUSIVE_UNVERIFIED"
    assert captured == {"provider": "deepseek", "api_key": "sk-env-resolved-key"}


def test_task_spec_and_proposal_accept_long_prose_rationale_and_regime() -> None:
    """L1-2: Prose rationale/regime/description fields stay synced between draft and sealed schemas."""
    long_prose = "Steady-state thermal regime. " * 25  # ~725 chars (> 400, <= 1200)
    draft = TaskSpecDraft(
        task_id="thermal_demo",
        physical_regime=long_prose,
        required_subsystems=("sink",),
        design_variables=(DesignVariableDraft(name="A", unit_expr="m^2", lo=0.05, hi=0.4),),
        objectives=(ObjectiveDraft(objective_id="min_a", metric_port="A", direction="MINIMIZE", unit_expr="m^2"),),
        constraints=(ConstraintDraft(constraint_id="t_lim", description="T <= 365 K " * 25,
                                     metric_port="T_s", comparator="<=", threshold=365.0, unit_expr="K"),),
        global_constants=(ConstantDraft(name="T_a", value=300.0, unit_expr="K"),),
    )
    spec = draft_to_task_spec(draft, "goal text")
    assert spec.physical_regime == long_prose
    prop = HypothesisProposal(
        target_subsystem="sink",
        candidate_component_id="sink_model",
        hypothesis_intent="NEW_SUBSYSTEM_MODEL",
        falsum_mode="MODE_A_NL",
        falsum_target_id="PARAM_SWEEP_UNIVERSAL",
        nl_hypothesis_brief="For A in [0.05, 0.4] m^2, T_s <= 400 K.",
        addresses_bottleneck_id="B1:t_lim",
        engineering_rationale=long_prose,
    )
    assert len(prop.engineering_rationale) > 400


def test_validate_proposal_rejects_bad_mode_b_and_premature_upper_bound(tmp_path) -> None:
    """L1-3: _validate_proposal rejects MODE_B_STRUCTURED without invar.form.* and B5 intent without B5 bottleneck."""
    task = lock_task_spec(
        task_id="demo_val",
        raw_goal_text="demo",
        physical_regime="demo",
        required_subsystems=("sub",),
        global_constants={},
        design_variables=(DesignVariableSpec(name="x", unit_expr="m", si_dim_q7=(0, 1, 0, 0, 0, 0, 0), lo=1.0, hi=2.0),),
        objectives=(ObjectiveSpec(objective_id="min_y", metric_port="y", direction="MINIMIZE",
                                  unit_expr="m", hypervolume_ref=10.0),),
        constraints=(),
    )
    gov = make_governor(tmp_path, run_id="r_val")
    _init_run_row(gov, "r_val")
    fsm = ArtifaxFSM(tmp_path, db=gov.db, governor=gov, task=task, run_id="r_val", agent=None, falsum=None)
    bns = [Bottleneck("B1:min_y", 1, 100.0, "NEW_SUBSYSTEM_MODEL", "missing y", {"metric_id": "min_y"})]
    check = fsm._validate_proposal(None, bns)

    bad_mode_b = HypothesisProposal(
        target_subsystem="sub",
        candidate_component_id="c1",
        hypothesis_intent="NEW_SUBSYSTEM_MODEL",
        falsum_mode="MODE_B_STRUCTURED",
        falsum_target_id="PARAM_SWEEP_UNIVERSAL",
        structured_target_form={"expression": "2*x"},
        addresses_bottleneck_id="B1:min_y",
        engineering_rationale="test",
    )
    err = check(bad_mode_b)
    assert err is not None and "invar.form." in err

    bad_b5 = HypothesisProposal(
        target_subsystem="sub",
        candidate_component_id="c1",
        hypothesis_intent="CERTIFY_PHYSICAL_UPPER_BOUND",
        falsum_mode="MODE_A_NL",
        falsum_target_id="PARAM_SWEEP_UNIVERSAL",
        nl_hypothesis_brief="y <= 10",
        addresses_bottleneck_id="B1:min_y",
        engineering_rationale="test",
    )
    err2 = check(bad_b5)
    assert err2 is not None and "B5" in err2


def test_nl_routing_non_thinking_max_tokens_and_budget_defaults() -> None:
    """L1-4: Non-thinking NL stages use right-sized max_tokens and BudgetLimits gives Mode A headroom."""
    assert resolve_nl_stage_route("nl_stage1", provider="deepseek").max_tokens == 3072
    assert resolve_nl_stage_route("nl_stage2_core", provider="deepseek").max_tokens == 4096
    lim = BudgetLimits()
    assert lim.max_tokens_per_falsum_run >= 45_000
    assert lim.max_tokens_per_cycle >= 60_000


def test_direct_design_var_objective_wires_and_evaluates_in_oracle_and_ir() -> None:
    """L1-5: Direct $DESIGN_VAR -> $OBJECTIVE wiring works across auto_wire, bottleneck, L2, and Python oracle."""
    q_m2 = (0, 2, 0, 0, 0, 0, 0)
    q_k = (0, 0, 0, 0, 1, 0, 0)
    task = lock_task_spec(
        task_id="dv_obj",
        raw_goal_text="Minimize A subject to T_s <= 365 K",
        physical_regime="thermal",
        required_subsystems=("sink",),
        global_constants={},
        design_variables=(DesignVariableSpec(name="A", unit_expr="m^2", si_dim_q7=q_m2, lo=0.05, hi=0.40),),
        objectives=(ObjectiveSpec(objective_id="min_a", metric_port="A", direction="MINIMIZE",
                                  unit_expr="m^2", hypervolume_ref=0.5),),
        constraints=(SystemConstraintSpec(constraint_id="t_lim", description="T_s <= 365",
                                          metric_port="T_s", comparator="<=", threshold=365.0,
                                          unit_expr="K", si_dim_q7=q_k),),
    )
    bns = rank_bottlenecks(task, None)
    assert bns[0].bottleneck_id == "B1:t_lim"  # physics constraint prioritized ahead of bare DV objective

    comp = seal_component(
        component_id="sink_thermal",
        subsystem_tag="sink",
        program_kind=ProgramKind.ALGEBRAIC_MAP,
        fidelity_tier=FidelityTier(2),
        ports=(
            PortSpec(name="A", role=SlotRole.INPUT_PORT, unit_expr="m^2", si_dim_q7=q_m2, domain_lo=0.05, domain_hi=0.4),
            PortSpec(name="T_s", role=SlotRole.OUTPUT_PORT, unit_expr="K", si_dim_q7=q_k),
        ),
        equations=({"kind": "assign", "target": "T_s", "expr": {
            "kind": "binary", "op": "add",
            "lhs": {"kind": "const", "num": "300", "den": "1"},
            "rhs": {"kind": "binary", "op": "div",
                    "lhs": {"kind": "const", "num": "8", "den": "1"},
                    "rhs": {"kind": "sym", "name": "A"}},
        }},),
        observables=(),
        constants={},
        provenance=ComponentProvenance(vault_run_id="v1", vault_manifest_blake3="a" * 64,
                                       sciir_digest="c" * 64, verdict="VERIFIED_DISCOVERY",
                                       proof_mode="INTERVAL_BNB", admitted_cycle=1),
    )
    wires = auto_wire(task, [comp])
    assert any(w.src_component == DESIGN_VAR and w.src_port == "A" and w.dst_component == OBJECTIVE for w in wires)
    ir = build_system_ir(task, [comp], wires, snapshot_seq=1, parent_digest=None)
    assert output_expression(ir, DESIGN_VAR, "A") == {"kind": "sym", "name": "A"}
    files = emit_oracle(ir)
    assert "$DESIGN_VAR" in files["system.json"]


def test_canonical_name_wiring_binds_d_2_to_d2_without_ambiguity() -> None:
    """L2-1: extend_wiring deterministically matches underscore/case variants (d_2 <-> d2) with exact Q7."""
    q_m = (0, 1, 0, 0, 0, 0, 0)
    task = lock_task_spec(
        task_id="canon_wire",
        raw_goal_text="two layer wall",
        physical_regime="cryo",
        required_subsystems=("wall",),
        global_constants={},
        design_variables=(
            DesignVariableSpec(name="d1", unit_expr="m", si_dim_q7=q_m, lo=0.02, hi=0.12),
            DesignVariableSpec(name="d2", unit_expr="m", si_dim_q7=q_m, lo=0.02, hi=0.12),
        ),
        objectives=(ObjectiveSpec(objective_id="min_d", metric_port="d_tot", direction="MINIMIZE",
                                  unit_expr="m", hypervolume_ref=0.3),),
        constraints=(),
    )
    comp = seal_component(
        component_id="wall_sum",
        subsystem_tag="wall",
        program_kind=ProgramKind.ALGEBRAIC_MAP,
        fidelity_tier=FidelityTier(2),
        ports=(
            PortSpec(name="d1", role=SlotRole.INPUT_PORT, unit_expr="m", si_dim_q7=q_m, domain_lo=0.02, domain_hi=0.12),
            PortSpec(name="d_2", role=SlotRole.INPUT_PORT, unit_expr="m", si_dim_q7=q_m, domain_lo=0.02, domain_hi=0.12),
            PortSpec(name="d_tot", role=SlotRole.OUTPUT_PORT, unit_expr="m", si_dim_q7=q_m),
        ),
        equations=({"kind": "assign", "target": "d_tot", "expr": {
            "kind": "binary", "op": "add",
            "lhs": {"kind": "sym", "name": "d1"},
            "rhs": {"kind": "sym", "name": "d_2"},
        }},),
        observables=(),
        constants={},
        provenance=ComponentProvenance(vault_run_id="v1", vault_manifest_blake3="a" * 64,
                                       sciir_digest="c" * 64, verdict="VERIFIED_DISCOVERY",
                                       proof_mode="INTERVAL_BNB", admitted_cycle=1),
    )
    wires, unresolved = extend_wiring(task, (), (), comp)
    assert unresolved == {}
    assert any(w.src_component == DESIGN_VAR and w.src_port == "d2" and w.dst_port == "d_2" for w in wires)


def test_cli_resume_parser_and_status_json_and_simulate_params() -> None:
    """L0-2: CLI parser accepts budget overrides on resume, --json on status, and --params on simulate."""
    ap = build_parser()
    rs = ap.parse_args(["resume", "--workspace", "/tmp/x", "--max-cost-usd", "0.25", "--max-cycles", "5"])
    assert rs.max_cost_usd == 0.25 and rs.max_cycles == 5
    st = ap.parse_args(["status", "--workspace", "/tmp/x", "--json"])
    assert st.json is True
    sm = ap.parse_args(["simulate", "--workspace", "/tmp/x", "--params", "d1=0.04,d2=0.045"])
    assert sm.point == ["d1=0.04,d2=0.045"]


def test_fsm_records_inconclusive_reason_code_into_next_cycle_context(tmp_path) -> None:
    """L2-1: _run_falsum records env.reason_code (not nonexistent failure_reason) into recent_inconclusive."""
    task = lock_task_spec(
        task_id="inc_demo",
        raw_goal_text="demo",
        physical_regime="demo",
        required_subsystems=("sub",),
        global_constants={},
        design_variables=(DesignVariableSpec(name="x", unit_expr="m", si_dim_q7=(0, 1, 0, 0, 0, 0, 0), lo=1.0, hi=2.0),),
        objectives=(ObjectiveSpec(objective_id="min_y", metric_port="y", direction="MINIMIZE",
                                  unit_expr="m", hypervolume_ref=10.0),),
        constraints=(),
    )
    gov = make_governor(tmp_path, run_id="r_inc")
    _init_run_row(gov, "r_inc")

    class _FakeFalsum:
        def invoke(self, **kwargs):
            return FalsumOutcomeEnvelope(
                invocation_mode="MODE_A_NL",
                verdict=FalsumVerdict.INCONCLUSIVE_UNVERIFIED,
                certification_basis="UNVERIFIED",
                proof_mode="NONE",
                vault_run_id="planning_demo",
                vault_dir=str(tmp_path / "vault"),
                vault_manifest_blake3="a" * 64,
                reason_code="PLANNING_VALIDATION_FAILED",
                wall_clock_s=0.1,
            )

    fsm = ArtifaxFSM(tmp_path, db=gov.db, governor=gov, task=task, run_id="r_inc", agent=None, falsum=_FakeFalsum())
    fsm.ctx["cycle_id"] = 1
    fsm.record = SimpleNamespace(falsum_verdict=None, vault_run_id=None, vault_manifest=None, outcome="", notes=[])
    fsm.ctx["proposal"] = HypothesisProposal(
        target_subsystem="sub",
        candidate_component_id="c1",
        hypothesis_intent="NEW_SUBSYSTEM_MODEL",
        falsum_mode="MODE_A_NL",
        falsum_target_id="PARAM_SWEEP_UNIVERSAL",
        nl_hypothesis_brief="y >= 0",
        addresses_bottleneck_id="B1:min_y",
        engineering_rationale="test",
    ).model_dump(mode="json")
    nxt = fsm._run_falsum()
    assert nxt == "EVALUATE_TERMINATION"
    assert fsm.ctx["recent_inconclusive"] == ["c1:c1:PLANNING_VALIDATION_FAILED"]
