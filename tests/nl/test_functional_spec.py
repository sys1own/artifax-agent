"""Functional spec algebra, schema-grounded diagnostics, repair-loop integrity and error taxonomy (zero network)."""
from __future__ import annotations

import asyncio
import copy
import json
import pathlib
import re

import pytest

from hypo_verify.ir.evidence import InconclusiveReasonCode
from hypo_verify.nl import compile_blueprint, contracts, frontend
from hypo_verify.nl.contracts import BlueprintPatch, IntentBlueprint, IntentFunctional, blueprint_from_wire
from hypo_verify.nl.functional_spec import (
    REPAIRABLE_CODES,
    REPAIRABLE_FIELDS,
    WIRE_FIELDS,
    canonicalize_functional,
    check_functional,
    plan_point_horizon,
)
from hypo_verify.nl.repair import apply_blueprint_patch, build_diagnostic_slice
from hypo_verify.nl.repair2 import BindFunctional, EditRejected, EditScript, EditWire, apply_edits, repair_blueprint
from tests.fixtures.nl.golden_blueprints import TRACE2, TRACE2_PROMPT
from tests.nl.core_fixtures import ScriptedCaller, bad, ok, tiny_core

NL_DIR = pathlib.Path(contracts.__file__).parent


def _fn(op: str = "max", lo: str = "", hi: str = "", fid: str = "A_min", target: str = "A") -> IntentFunctional:
    return IntentFunctional(id=fid, op=op, target=target, window_low=lo, window_high=hi)


def _trace2(op: str, lo: str, hi: str, horizon_high: str = "60") -> dict:
    p = copy.deepcopy(TRACE2)
    p["functionals"] = [dict(id="A_min", op=op, target="A", window_low=lo, window_high=hi)]
    p["horizon_high"] = horizon_high
    return p


def _diags(payload: dict):
    res = compile_blueprint(payload, mode="research", user_prompt=TRACE2_PROMPT)
    return res, tuple(d for d in res.diagnostics if d.offending_collection == "functionals")


# ------------------------------------------------------------------ point vs interval semantics

def test_final_with_a_window_ending_at_the_horizon_end_drops_the_window_and_seals() -> None:
    for lo, hi in (("60", "60"), ("0", "60"), ("30", "60")):
        res, fdiags = _diags(_trace2("final", lo, hi))
        assert res.ok and not fdiags, res.diagnostics
        assert res.blueprint.functionals[0].window_low == "" and res.blueprint.functionals[0].window_high == ""


def test_a_stale_degenerate_window_after_max_to_final_repair_is_ignored_not_rejected() -> None:
    # Lowering alone (no normalization) must also accept a redundant window on a point op
    fn = _fn("final", "60", "60")
    assert check_functional(fn, (0.0, 60.0), "t") is None


def test_max_over_a_degenerate_window_at_the_horizon_end_is_the_final_value() -> None:
    fn, note = canonicalize_functional(_fn("max", "60", "60"), ("0", "60"))
    assert fn.op == "final" and not fn.window_low and not fn.window_high and note and "functional_point_window_to_final" in note
    res, fdiags = _diags(_trace2("max", "60", "60"))
    assert res.ok and not fdiags and res.blueprint.functionals[0].op == "final"
    assert any("Functional window normalized" in a for a in res.advisories)  # the mutation is transparent


def test_point_query_before_the_horizon_end_integrates_exactly_to_that_time() -> None:
    # t = 8 inside the default horizon: the horizon ends at the query time, never silently stretched over [8, 10]
    p = _trace2("max", "8", "8", horizon_high="")
    p["intent_items"] = [i for i in p["intent_items"]]
    res, fdiags = _diags(p)
    assert res.ok, res.diagnostics
    assert res.blueprint.horizon_high == "8" and res.horizon_override == (0.0, 8.0)
    assert res.blueprint.functionals[0].op == "final" and not res.blueprint.functionals[0].window_low


def test_point_query_is_not_trimmed_when_another_functional_reduces_the_whole_horizon() -> None:
    fns = [_fn("max", "8", "8", fid="a"), _fn("min", "", "", fid="b")]
    assert plan_point_horizon(fns, "0", "10") is None
    fns = [_fn("max", "8", "8", fid="a"), _fn("max", "3", "6", fid="b")]
    assert plan_point_horizon(fns, "0", "10") is not None
    fns = [_fn("max", "8", "8", fid="a"), _fn("max", "9", "9", fid="b")]
    assert plan_point_horizon(fns, "0", "10") is None


def test_final_strictly_before_the_horizon_end_is_a_capability_error_not_a_malformed_spec() -> None:
    problem = check_functional(_fn("final", "3", "8"), (0.0, 10.0), "t")
    assert problem and problem.code == "E_UNSUPPORTED_FUNCTIONAL" and "eval_at" in problem.message


# ------------------------------------------------------------------ error taxonomy + wire field names

@pytest.mark.parametrize("op, lo, hi, expected", [("peak_abs", "5", "5", "E_INVALID_FUNCTIONAL_WINDOW"), ("max", "9", "4", "E_INVALID_FUNCTIONAL_WINDOW"),
                                                  ("max", "5", "", "E_INVALID_FUNCTIONAL_WINDOW"), ("max", "a", "b", "E_INVALID_FUNCTIONAL_WINDOW"),
                                                  ("max", "-3", "4", "E_INVALID_FUNCTIONAL_WINDOW"), ("max", "5", "90", "E_INVALID_FUNCTIONAL_WINDOW")])
def test_malformed_interval_windows_are_repairable_and_name_the_wire_fields(op: str, lo: str, hi: str, expected: str) -> None:
    p = _trace2(op, lo, hi)
    p["functionals"][0]["target"] = "A"
    res, fdiags = _diags(p)
    assert not res.ok and fdiags and all(d.error_code == expected for d in fdiags), res.diagnostics
    text = " ".join([fdiags[0].math_explanation, *fdiags[0].valid_options])
    assert "window_low" in text and "window_high" in text
    assert not re.search(r"\bwindow=\[", text) and "E_UNSUPPORTED_FUNCTIONAL" not in {d.error_code for d in fdiags}


def test_period_is_the_only_true_capability_boundary_and_is_not_patchable() -> None:
    res, fdiags = _diags(_trace2("period", "", ""))
    assert [d.error_code for d in fdiags] == ["E_UNSUPPORTED_FUNCTIONAL"]
    slc = build_diagnostic_slice(res.blueprint, res.diagnostics, attempt_number=1)
    assert not any(t.startswith("functionals:") for t in slc.allowed_patch_targets)  # fail fast: nothing to repair


def test_repairable_functional_diagnostics_open_exactly_the_wire_fields() -> None:
    res, fdiags = _diags(_trace2("max", "9", "4"))
    slc = build_diagnostic_slice(res.blueprint, res.diagnostics, attempt_number=1)
    allowed = {t for t in slc.allowed_patch_targets if t.startswith("functionals:")}
    assert allowed == {"functionals:A_min", *(f"functionals:A_min.{f}" for f in REPAIRABLE_FIELDS)}
    assert "window_low" in slc.def_use_context_json and "A_min" in slc.def_use_context_json


# ------------------------------------------------------------------ diagnostic <-> patcher parity (drift guard)

_ITEM_MODELS = {"symbols": contracts.IntentSymbol, "equations": contracts.IntentEquation, "families": contracts.IntentFamily,
                "conservation_pools": contracts.IntentPool, "functionals": contracts.IntentFunctional,
                "intent_items": contracts.IntentClaim, "analyses": contracts.IntentAnalysis,
                "assumptions_ledger": contracts.IntentAssumption}
_FIELD_REF = re.compile(r"\b(" + "|".join(_ITEM_MODELS) + r"):[A-Za-z0-9_]+\.([A-Za-z_]+)")


def _field_refs(text: str):
    return _FIELD_REF.findall(text)


def test_every_advertised_field_reference_is_a_real_wire_field() -> None:
    probes = [_trace2(op, lo, hi) for op, lo, hi in (("peak_abs", "5", "5"), ("max", "9", "4"), ("max", "5", ""), ("final", "3", "8"),
                                                     ("period", "", ""), ("max", "x", "y"), ("peak_abs", "-1", "5"))]
    seen = 0
    for p in probes:
        res, fdiags = _diags(p)
        slc = build_diagnostic_slice(res.blueprint, res.diagnostics, attempt_number=1)
        for d in fdiags:
            for coll, fld in _field_refs(" ".join([d.math_explanation, *d.valid_options])):
                assert fld in _ITEM_MODELS[coll].model_fields, (d.error_code, coll, fld)
                seen += 1
        for tgt in slc.allowed_patch_targets:
            if "." in tgt:
                coll, rest = tgt.split(":", 1)
                if coll in _ITEM_MODELS:
                    assert rest.split(".", 1)[1] in _ITEM_MODELS[coll].model_fields, tgt
    assert seen >= 6


def test_no_nl_module_names_a_functional_window_field_that_does_not_exist() -> None:
    offenders = []
    for path in sorted(NL_DIR.glob("*.py")):
        for no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"(?<![A-Za-z_])window=\[|functionals:[^\s\"']*\.window(?![_A-Za-z])", line):
                offenders.append(f"{path.name}:{no}: {line.strip()[:100]}")
    assert not offenders, offenders


def test_legacy_and_typed_repair_cover_every_repairable_functional_field() -> None:
    assert set(REPAIRABLE_FIELDS) == {"op", "target", "window_low", "window_high"} and "id" in WIRE_FIELDS
    typed = set(BindFunctional.model_fields)
    assert set(REPAIRABLE_FIELDS) <= typed
    wire = set(EditWire.model_fields)
    assert {"functional_op", "functional_target", "window_low", "window_high"} <= wire
    assert REPAIRABLE_CODES == {"E_INVALID_FUNCTIONAL_WINDOW", "E_INVALID_FUNCTIONAL_SPEC"}


def test_legacy_patcher_applies_wire_fields_and_rejection_lists_the_valid_ones() -> None:
    res, _ = _diags(_trace2("max", "9", "4"))
    slc = build_diagnostic_slice(res.blueprint, res.diagnostics, attempt_number=1)

    def patch(field: str, value: str):
        return BlueprintPatch(patch_version="invar.patch.v1", residual_clarification=[], operations=[
            dict(op="replace", collection="functionals", target_id="A_min", field=field, value_json=json.dumps(value))])

    bad_apply = apply_blueprint_patch(res.blueprint, patch("window", "[4,9]"), allowed_targets=slc.allowed_patch_targets,
                                      mode="research", claim_lock_before=res.claim_lock)
    assert not bad_apply.ok and "window_low" in bad_apply.error and "window_high" in bad_apply.error
    good = apply_blueprint_patch(res.blueprint, BlueprintPatch(patch_version="invar.patch.v1", residual_clarification=[], operations=[
        dict(op="replace", collection="functionals", target_id="A_min", field="window_low", value_json='"4"'),
        dict(op="replace", collection="functionals", target_id="A_min", field="window_high", value_json='"9"')]),
        allowed_targets=slc.allowed_patch_targets, mode="research", claim_lock_before=res.claim_lock)
    assert good.ok and compile_blueprint(good.blueprint, mode="research", user_prompt=TRACE2_PROMPT).ok


# ------------------------------------------------------------------ typed (core) repair of functional specs

def _wire(**kw) -> EditWire:
    base = dict(operation="BindFunctional", target_id="q_min", unit="", role="", value_expr="", domain_low="", domain_high="",
                new_lhs="", new_rhs="", new_guard="", functional_op="", functional_target="", window_low="", window_high="",
                form="", rationale="repair")
    base.update(kw)
    return EditWire(**base)


def _core_bp(lo: str, hi: str, op: str = "max") -> IntentBlueprint:
    from hypo_verify.nl.assemble import assemble_blueprint
    from hypo_verify.nl.core_schema import IntentCore

    c = tiny_core()
    c["functionals"][0].update(op=op, window_low=lo, window_high=hi)
    return assemble_blueprint(IntentCore.model_validate(c)).blueprint


def test_typed_repair_replaces_a_malformed_window_and_can_turn_max_into_final() -> None:
    from hypo_verify.nl.repair2 import to_typed_edit

    bp = _core_bp("4", "2")
    fixed = apply_edits(bp, [to_typed_edit(_wire(window_low="1", window_high="4"))])
    assert (fixed.functionals[0].window_low, fixed.functionals[0].window_high) == ("1", "4")
    as_final = apply_edits(bp, [to_typed_edit(_wire(functional_op="final", window_low="none"))])
    assert as_final.functionals[0].op == "final" and not as_final.functionals[0].window_low


def test_typed_repair_never_changes_a_well_formed_window_or_op() -> None:
    from hypo_verify.nl.repair2 import to_typed_edit

    bp = _core_bp("1", "4")
    for kw in (dict(window_low="2", window_high="3"), dict(functional_op="min"), dict(window_low="none")):
        with pytest.raises(EditRejected):
            apply_edits(bp, [to_typed_edit(_wire(**kw))])


def test_typed_repair_end_to_end_seals_after_one_functional_edit() -> None:
    bp = _core_bp("4", "2")
    cres = compile_blueprint(bp, mode="research", user_prompt="q(0) = 3.0 mM decays with k_rate = 0.1 1/s over t in [0, 5] s. Claim: q stays at least 1.0 mM.")
    assert not cres.ok and {d.error_code for d in cres.diagnostics} == {"E_INVALID_FUNCTIONAL_WINDOW"}
    script = EditScript(schema_version="invar.edit_script.v1", residual_clarification=[],
                        edits=[_wire(window_low="none")])
    caller = ScriptedCaller({"nl_repair": [ok(script.model_dump())]})
    rep = asyncio.run(repair_blueprint(cres.blueprint or bp, cres, prompt="q(0) = 3.0 mM decays with k_rate = 0.1 1/s over t in [0, 5] s. Claim: q stays at least 1.0 mM.",
                                       llm_call=caller, load_prompt=lambda _n: "repair"))
    assert rep.ok and rep.llm_calls == 1 and rep.halt_reason == ""


# ------------------------------------------------------------------ legacy repair loop control flow + taxonomy

class _Recorder(ScriptedCaller):
    def __init__(self, script):
        super().__init__(script)
        self.messages: list[tuple[str, str]] = []

    async def __call__(self, stage, messages, schema):
        self.messages.append((stage, messages[-1]["content"]))
        return await super().__call__(stage, messages, schema)


def _run_legacy(caller, monkeypatch, payload: dict):
    monkeypatch.setenv("HYPO_NL_STAGE2", "legacy")
    counter = {"compiles": 0}
    real = frontend.compile_blueprint

    def counting(*a, **k):
        counter["compiles"] += 1
        return real(*a, **k)

    monkeypatch.setattr(frontend, "compile_blueprint", counting)
    fe = asyncio.run(frontend.run_frontend(TRACE2_PROMPT, mode="research", llm_caller=caller, skip_stage1=True))
    return fe, counter


def _patch_result(field: str, *values: tuple[str, str]):
    ops = [dict(op="replace", collection="functionals", target_id="A_min", field=f, value_json=json.dumps(v)) for f, v in values] \
        or [dict(op="replace", collection="functionals", target_id="A_min", field=field, value_json='"4"')]
    return ok(dict(patch_version="invar.patch.v1", operations=ops, residual_clarification=[]))


def test_rejected_patches_never_recompile_an_unchanged_blueprint_and_halt_with_the_reason(monkeypatch) -> None:
    payload = _trace2("max", "9", "4")
    caller = _Recorder({"nl_stage2": [ok(payload)], "nl_repair": [_patch_result("window"), _patch_result("window")]})
    fe, counter = _run_legacy(caller, monkeypatch, payload)
    assert not fe.ok
    assert counter["compiles"] == 1  # the unchanged blueprint was compiled once, never again
    assert [c for c in caller.calls if c.startswith("nl_repair")] == ["nl_repair_1", "nl_repair_2"]
    assert fe.halt_reason.startswith("REPAIR_PATCH_REJECTED") and "window_low" in fe.halt_reason
    # the second repair prompt carries the schema-grounded rejection (valid wire fields), not a blind retry
    second = [m for s, m in caller.messages if s == "nl_repair_2"][0]
    assert "rejected by the deterministic applier" in second and "window_low" in second
    # a malformed (repairable) window is never filed under unsupported-archetype
    assert fe.reason_code is InconclusiveReasonCode.NL_FRONTEND_UNRESOLVED
    assert "E_INVALID_FUNCTIONAL_WINDOW" in fe.failure_summary() and "E_UNSUPPORTED_FUNCTIONAL" not in fe.failure_summary()


def test_a_valid_wire_field_patch_repairs_in_one_round(monkeypatch) -> None:
    payload = _trace2("max", "9", "4")
    caller = _Recorder({"nl_stage2": [ok(payload)],
                        "nl_repair": [_patch_result("", ("window_low", "4"), ("window_high", "9"))]})
    fe, counter = _run_legacy(caller, monkeypatch, payload)
    assert fe.ok and counter["compiles"] == 2 and fe.compile_repair_count == 1
    assert [c for c in caller.calls if c.startswith("nl_repair")] == ["nl_repair_1"]


def test_a_rejected_then_valid_patch_spends_exactly_two_repair_calls_and_two_compiles(monkeypatch) -> None:
    payload = _trace2("max", "9", "4")
    caller = _Recorder({"nl_stage2": [ok(payload)],
                        "nl_repair": [_patch_result("window"), _patch_result("", ("window_low", "4"), ("window_high", "9"))]})
    fe, counter = _run_legacy(caller, monkeypatch, payload)
    assert fe.ok and counter["compiles"] == 2 and fe.compile_repair_count == 2


def test_capability_boundary_fails_fast_without_burning_repair_calls(monkeypatch) -> None:
    payload = _trace2("period", "", "")
    caller = _Recorder({"nl_stage2": [ok(payload)], "nl_repair": [bad("must not be called")]})
    fe, counter = _run_legacy(caller, monkeypatch, payload)
    assert not fe.ok and counter["compiles"] == 1
    assert not [c for c in caller.calls if c.startswith("nl_repair")]
    assert fe.reason_code is InconclusiveReasonCode.NL_UNSUPPORTED_ARCHETYPE


def test_terminal_error_text_is_never_cut_mid_word() -> None:
    from hypo_verify.research.pipeline import _clip_error

    text = "word " * 1000
    clipped = _clip_error(ValueError(text), limit=300)
    assert clipped.endswith("…") and len(clipped) <= 302 and not clipped[:-2].endswith("wor")
    assert _clip_error(ValueError("short")) == "short"


def test_blueprint_wire_roundtrip_still_validates() -> None:  # guards the widened ErrorCode literal
    assert isinstance(blueprint_from_wire(copy.deepcopy(TRACE2)), IntentBlueprint)
