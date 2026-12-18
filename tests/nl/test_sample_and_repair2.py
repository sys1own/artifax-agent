"""M2 gate: adaptive Best-of-N sampler, typed edit algebra, Tier-0 repair, monotone rollback (zero LLM tokens)."""
from __future__ import annotations

import asyncio

import pytest

from hypo_verify.llm.structured import StructuredResult
from hypo_verify.nl import compile_blueprint, load_prompt_text
from hypo_verify.nl.assemble import assemble_blueprint
from hypo_verify.nl.contracts import blueprint_from_wire
from hypo_verify.nl.core_schema import intent_core_from_wire
from hypo_verify.nl.fidelity import compute_claim_lock
from hypo_verify.nl.repair2 import (
    AssignCoefficientUnit,
    DefineSymbol,
    EditRejected,
    EditScript,
    EditWire,
    RewriteEquation,
    SetDomain,
    apply_edits,
    edit_script_wire_schema,
    repair_blueprint,
    severity,
    to_typed_edit,
)
from hypo_verify.nl.sample import SamplerConfig, sample_stage2
from tests.nl.core_fixtures import TINY_PROMPT, ScriptedCaller, bad, broken_core, ok, q, tiny_core


def run(coro):
    return asyncio.run(coro)


def _bp(core):
    return assemble_blueprint(intent_core_from_wire(core), user_prompt=TINY_PROMPT).blueprint


def _fail(core):
    bp = _bp(core)
    res = compile_blueprint(bp, mode="research", user_prompt=TINY_PROMPT)
    assert not res.ok
    return bp, res


def _edit(op, target, **kw) -> EditWire:
    base = dict(operation=op, target_id=target, unit="", role="", value_expr="", domain_low="", domain_high="",
                new_lhs="", new_rhs="", new_guard="", functional_op="", functional_target="", window_low="",
                window_high="", form="", rationale="r")
    base.update(kw)
    return EditWire(**base)


def _script(*edits, clar=()):
    return ok(EditScript(schema_version="invar.edit_script.v1", edits=list(edits),
                         residual_clarification=list(clar)).model_dump())


# ---------------------------------------------------------------- sampler

def _drawer(results):
    calls = []

    async def draw(i):
        calls.append(i)
        return results[i] if i < len(results) else bad("exhausted")

    return draw, calls


def test_clean_first_draw_costs_exactly_one_call() -> None:
    draw, calls = _drawer([ok(tiny_core())])
    out = run(sample_stage2(draw, prompt=TINY_PROMPT, config=SamplerConfig(n_max=3)))
    assert calls == [0] and out.early_exit and out.chosen is not None and out.chosen.index == 0
    assert out.input_tokens == 100 and out.output_tokens == 50


def test_failed_first_draw_triggers_a_wave_and_best_clean_is_chosen() -> None:
    draw, calls = _drawer([ok(broken_core()), bad("garbage"), ok(tiny_core())])
    out = run(sample_stage2(draw, prompt=TINY_PROMPT, config=SamplerConfig(n_max=3, first_wave=1, wave_size=2)))
    assert calls == [0, 1, 2] and out.waves == 2
    assert out.chosen is not None and out.chosen.index == 2
    assert out.best_failed is not None and out.best_failed.index == 0


def test_ranker_never_rewards_bloat_and_penalises_unused_free_symbols() -> None:
    bloated = tiny_core()
    bloated["quantities"] += [q("z1", "1", "parameter", "1"), q("z2", "1", "parameter", "2"), q("z3", "1", "parameter", "3")]
    draw, _ = _drawer([ok(bloated), ok(tiny_core()), ok(tiny_core())])
    # force all three to be evaluated by making the first wave cover them and no early exit on fidelity < 1
    out = run(sample_stage2(draw, prompt=TINY_PROMPT + " Also 4.5 and 7.25 are context.",
                            config=SamplerConfig(n_max=3, first_wave=3)))
    assert out.chosen is not None and out.chosen.index in (1, 2)
    assert len(out.chosen.blueprint.symbols) == 3  # the lean model wins over the 6-quantity one


def test_model_refusal_is_honoured_without_resampling() -> None:
    refused = tiny_core(feasibility_verdict="REFUSED_IMPOSSIBLE", equations=[], functionals=[], claims=[],
                        quantities=[], problem_summary="not formalisable", independent_var="", horizon_low="", horizon_high="")
    draw, calls = _drawer([ok(refused), ok(tiny_core())])
    out = run(sample_stage2(draw, prompt=TINY_PROMPT, config=SamplerConfig(n_max=3)))
    assert calls == [0]
    assert out.chosen is not None and out.chosen.compile.early_verdict == "REFUSED_IMPOSSIBLE"


def test_draw_exception_is_a_failed_candidate_not_a_crash() -> None:
    async def draw(i):
        if i == 0:
            raise RuntimeError("transport down")
        return ok(tiny_core())

    out = run(sample_stage2(draw, prompt=TINY_PROMPT, config=SamplerConfig(n_max=2, first_wave=1, wave_size=1)))
    assert out.candidates[0].error.startswith("draw failed") and out.chosen is not None and out.chosen.index == 1


# ---------------------------------------------------------------- edit algebra

def test_edit_wire_is_portable_and_flat() -> None:
    schema = edit_script_wire_schema()
    assert schema["additionalProperties"] is False
    assert "anyOf" not in str(schema) and "oneOf" not in str(schema)


def test_edits_validate_targets_before_applying() -> None:
    bp = _bp(tiny_core())
    for typed, msg in (
        (SetDomain(symbol="nope", domain_low="0", domain_high="1"), "unknown symbol"),
        (RewriteEquation(target_id="eq_nope", new_rhs="1"), "unknown equation"),
        (AssignCoefficientUnit(symbol="k_rate", unit="1/s"), "declared unit"),  # declared SI units are never reassigned
    ):
        with pytest.raises(EditRejected, match=msg):
            apply_edits(bp, [typed])
    with pytest.raises(EditRejected):
        to_typed_edit(_edit("DefineSymbol", "x"))  # role "" is not a valid role: malformed, never applied


def test_set_domain_never_changes_a_stated_bound() -> None:
    core = tiny_core()
    core["quantities"].append(q("R", "ohm", "sweep_param", low="0", high="", sign="positive"))
    bp = _bp(core)
    with pytest.raises(EditRejected, match="stated bounds are never changed"):
        apply_edits(bp, [SetDomain(symbol="R", domain_low="1", domain_high="10")])
    new = apply_edits(bp, [SetDomain(symbol="R", domain_high="1000", rationale="search box")], prompt=TINY_PROMPT)
    assert next(s for s in new.symbols if s.name == "R").domain_high == "1000"
    assert any("typed repair" in a.assumption_text for a in new.assumptions_ledger)  # transparent, never silent


def test_coefficient_unit_only_for_unknown_and_is_recorded() -> None:
    core = tiny_core()
    core["quantities"].append(q("c_emp", "unknown", "parameter", "2.5"))
    bp = _bp(core)
    new = apply_edits(bp, [AssignCoefficientUnit(symbol="c_emp", unit="W/K", rationale="balance")])
    assert next(s for s in new.symbols if s.name == "c_emp").unit == "W/K"
    assert any("InferredCoefficientUnit" in a.assumption_text for a in new.assumptions_ledger)


# ---------------------------------------------------------------- Tier 0 / orchestrator

def test_tier0_resolves_a_unique_alias_with_zero_llm_calls() -> None:
    core = tiny_core()
    core["quantities"][2]["name"] = "k_rate"
    bp = _bp(core)
    # Introduce the alias defect AFTER assembly (the assembler would already have fixed it): K_rate vs k_rate
    data = bp.model_dump(mode="json")
    data["equations"][0]["rhs"] = "-K_rate * q"
    bp = blueprint_from_wire(data, mode="research")
    cres = compile_blueprint(bp, mode="research", user_prompt=TINY_PROMPT)
    assert not cres.ok and cres.diagnostics[0].error_code == "E_UNDEFINED_SYMBOL"
    rep = run(repair_blueprint(bp, cres, prompt=TINY_PROMPT, llm_call=None, load_prompt=load_prompt_text))
    assert rep.ok and rep.llm_calls == 0
    assert rep.attempts[0].tier == 0 and rep.attempts[0].outcome == "accepted"
    assert compute_claim_lock(rep.blueprint) == compute_claim_lock(bp)


def test_tier0_never_turns_a_typo_into_a_free_variable() -> None:
    bp, cres = _fail(broken_core("kk_unknown"))
    rep = run(repair_blueprint(bp, cres, prompt=TINY_PROMPT, llm_call=None, load_prompt=load_prompt_text))
    assert not rep.ok and "kk_unknown" not in {s.name for s in rep.blueprint.symbols}


def test_tier1_typed_rewrite_repairs_and_counts_one_llm_call() -> None:
    bp, cres = _fail(broken_core("kk_unknown"))
    caller = ScriptedCaller({"nl_repair": [_script(_edit("RewriteEquation", "eq_decay", new_rhs="-k_rate * q"))]})
    rep = run(repair_blueprint(bp, cres, prompt=TINY_PROMPT, llm_call=caller, load_prompt=load_prompt_text))
    assert rep.ok and rep.llm_calls == 1 and caller.calls == ["nl_repair_1"]
    assert rep.input_tokens == 100 and rep.output_tokens == 50


def test_audit_failure_modes_are_handled_without_crash_and_without_lock_mutation() -> None:
    """PATCH_SCHEMA_INVALID / INVALID_VALUE_JSON / PATCH_TARGET_FORBIDDEN style failures from the 54-draw audit."""
    bp, cres = _fail(broken_core("kk_unknown"))
    lock = compute_claim_lock(bp)
    caller = ScriptedCaller({"nl_repair": [
        StructuredResult(ok=False, error="INVALID_VALUE_JSON: Extra data: line 1 column 2 (char 1)"),
        _script(_edit("RewriteEquation", "eq_does_not_exist", new_rhs="1")),   # target forbidden / nonexistent
    ]})
    rep = run(repair_blueprint(bp, cres, prompt=TINY_PROMPT, llm_call=caller, load_prompt=load_prompt_text))
    assert not rep.ok and rep.llm_calls == 2 and rep.halt_reason == "MAX_REPAIRS_REACHED"
    assert [a.outcome.split(":")[0] for a in rep.attempts if a.tier == 1] == ["rejected", "rejected"]
    assert compute_claim_lock(rep.blueprint) == lock


def test_non_improving_edit_is_rolled_back_and_claim_lock_edit_is_rolled_back() -> None:
    core = tiny_core()
    core["quantities"].append(q("c_emp", "unknown", "parameter", "2.5"))
    core["claims"][0]["lhs"] = "q_min * c_emp"  # the claim now depends on c_emp's unit: it is inside the Claim Lock
    bp = _bp(core)
    cres = compile_blueprint(bp, mode="research", user_prompt=TINY_PROMPT)
    assert not cres.ok
    lock = compute_claim_lock(bp)
    # (a) assigning the claim-referenced symbol's unit changes the lock digest -> CLAIM_LOCK_VIOLATION rollback
    caller = ScriptedCaller({"nl_repair": [_script(_edit("AssignCoefficientUnit", "c_emp", unit="1"))]})
    rep = run(repair_blueprint(bp, cres, prompt=TINY_PROMPT, llm_call=caller, load_prompt=load_prompt_text))
    assert any(a.outcome == "rolled_back:CLAIM_LOCK_VIOLATION" for a in rep.attempts)
    assert compute_claim_lock(rep.blueprint) == lock
    # (b) a rewrite that still fails the same way does not strictly improve severity -> rolled back
    caller2 = ScriptedCaller({"nl_repair": [_script(_edit("RewriteEquation", "eq_decay", new_rhs="-k_rate * q"))]})
    bp2, cres2 = _fail(broken_core("kk_unknown"))
    rep2 = run(repair_blueprint(bp2, cres2, prompt=TINY_PROMPT, llm_call=caller2, load_prompt=load_prompt_text))
    assert rep2.ok  # this rewrite removes the undefined name, so it IS an improvement
    caller3 = ScriptedCaller({"nl_repair": [_script(_edit("RewriteEquation", "eq_decay", new_rhs="-kk_unknown * q + 0"))]})
    rep3 = run(repair_blueprint(bp2, cres2, prompt=TINY_PROMPT, llm_call=caller3, load_prompt=load_prompt_text))
    assert not rep3.ok and any(a.outcome.startswith("rolled_back:no strict improvement") for a in rep3.attempts)
    assert rep3.blueprint.equations[0].rhs == bp2.equations[0].rhs  # rollback restored the pre-edit model


def test_severity_is_stage_aware_and_strictly_ordered() -> None:
    _, structure_fail = _fail(broken_core())
    ok_res = compile_blueprint(_bp(tiny_core()), mode="research", user_prompt=TINY_PROMPT)
    assert severity(ok_res) == (0, 0, 0, 0) and severity(structure_fail) > severity(ok_res)
    fp_seen = frozenset({__import__("hypo_verify.nl.repair", fromlist=["x"]).compute_diagnostic_fingerprint(structure_fail.diagnostics)})
    assert severity(structure_fail, seen_fingerprints=fp_seen) > severity(structure_fail)


def test_define_symbol_is_fill_only_and_ledgered() -> None:
    bp = _bp(tiny_core())
    with pytest.raises(EditRejected):
        apply_edits(bp, [DefineSymbol(name="k_rate", unit="1/s", role="constant", value_expr="9")])  # nothing empty to fill
    new = apply_edits(bp, [DefineSymbol(name="eps_new", unit="1", role="constant", value_expr="0.5", rationale="r")])
    assert any(s.name == "eps_new" and s.provenance == "assumed_default" for s in new.symbols)
    assert any(a.symbol_or_eq_ref == "eps_new" for a in new.assumptions_ledger)


