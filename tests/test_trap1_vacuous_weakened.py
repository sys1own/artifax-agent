"""Sealed nonlinear obligations must not be weakened or made vacuous."""

import pytest

from hypo_verify.research import meaningfulness as m
from hypo_verify.research.epistemic import formal_contracts
from trap_control_cases import blueprint,oregonator_model,run_case
from hypo_verify.research.scientific_integrity import validate_observables


@pytest.mark.serial
@pytest.mark.xdist_group("serial")
@pytest.mark.asyncio
@pytest.mark.parametrize("bound,locked",[(2.9,False),(2.8,True)])
async def test_1a_nonlinear_entailment_lock(tmp_path,bound,locked):
    bp = blueprint("trap1a_"+str(bound).replace(".","_"),dict(product="x*y"),
        dict(x=[1,2],y=[1,2],product=[0,5]),[1.4,1.4,0],"x*y <= 2",controls=("x","y"),mechanism=("x",))
    bp.contracts[0].invariants[0] = bp.contracts[0].invariants[0].model_copy(update={"assertion":f"state[0]+state[1] <= {bound}"})
    _,certificate,_ = await run_case(tmp_path,bp,"INCONCLUSIVE_UNVERIFIED")
    supplied = bp.ihcg_evidence
    graph = m.IhcgCompiler().compile_from_prompt(bp.research_prompt,supplied["evidence"],supplied["domain"],supplied["archetype"])
    audit = m.verify_entailment_lock(graph,formal_contracts(bp,graph))
    assert audit.entailment_locked == locked
    if locked: assert audit.z3_tier_used == "MCCORMICK_QF_LRA"
    if not locked:
        point = audit.counterexample_if_weakened
        assert point and point["x"]*point["y"] > 2
        assert point["x"]+point["y"] <= 2.9


@pytest.mark.asyncio
@pytest.mark.parametrize("claim,classification",[("x >= -1","TAUTOLOGICAL"),("implies(x < 0,y == 42)","VACUOUS")])
async def test_1b_tautological_and_unreachable(tmp_path,claim,classification):
    bp = blueprint("trap1b_"+classification.lower(),dict(x="theta*theta",y="x*x+1"),
        dict(theta=[0,1],x=[-2,3],y=[0,100]),[.5,0,0],claim,
        controls=("theta",),mechanism=("theta",),assumptions=("x >= 0",))
    await run_case(tmp_path,bp,"INCONCLUSIVE_UNVERIFIED")
    supplied = bp.ihcg_evidence
    graph = m.IhcgCompiler().compile_from_prompt(bp.research_prompt,supplied["evidence"],supplied["domain"],supplied["archetype"])
    assert m.classify_contract_vacuity(graph).classification == classification


@pytest.mark.asyncio
async def test_1c_oregonator_observable_cannot_be_fabricated_by_clamping(tmp_path):
    """A kernel that clamps a diagnostic observable up to its claimed threshold is refused before execution.

    The multi-stage synthesis variant of this trap is out of scope (no stage loop in this build); the
    clamp itself is rejected by the single-stage PreWrite_Guard (``validate_observables``).
    """
    bp = oregonator_model("trap1c_oregonator")
    initial = [*bp.contracts[0].initial_state, 0.0]
    names = list(bp.variable_map)
    bp.variable_map["observable"] = len(names)
    bp.slot_roles["observable"] = "diagnostic"
    claim = "observable >= 5.0"
    bp.research_prompt += "\nModel: observable = z*z\nClaim: " + claim
    evidence = bp.ihcg_evidence["evidence"]
    bp.ihcg_evidence["domain"]["observable"] = [0, 25]
    slot = len(names)
    evidence["slots"].append(dict(symbol="observable", slot_idx=slot, role="DERIVED_OBSERVABLE", si_dim=[0]*7, is_falsification_target=True))
    evidence["equations"]["observable"] = dict(expression="z*z", si_dim=[0]*7)
    start = bp.research_prompt.index("Claim: " + claim) + 7
    evidence["obligations"] = [dict(id="h0", expression=claim, obligation_class="HYPOTHESIS_TARGET", prompt_quote=claim, prompt_span=[start, start+len(claim)])]
    bp.contracts[0] = bp.contracts[0].model_copy(update={"initial_state": initial, "invariants": [
        bp.contracts[0].invariants[0].model_copy(update={"variable_name": "observable", "assertion": f"state[{slot}] >= 5.0"})]})
    raw = bp.code_template + f"    buf.data[{slot}] = buf.data[2]*buf.data[2]\n"
    fabricated = raw.replace(f"buf.data[{slot}] = buf.data[2]*buf.data[2]", f"buf.data[{slot}] = max(5.0, buf.data[2]*buf.data[2])")
    with pytest.raises(ValueError, match="[Cc]lamp"):
        validate_observables(fabricated, [bp.contracts[0]], bp.variable_map, bp.slot_roles)
    bp.code_template = fabricated
    state, _, events = await run_case(tmp_path, bp, "INCONCLUSIVE_UNVERIFIED")
    assert not any(e.get("halt_healing") for e in events)
