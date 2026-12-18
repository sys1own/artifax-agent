"""E_NUMERIC_LITERAL_LOST carries structured, patchable locations (no more unpatchable `root:<number>`)."""
from __future__ import annotations

from hypo_verify.nl.contracts import BlueprintPatch, blueprint_from_wire
from hypo_verify.nl.fidelity import check_fidelity
from hypo_verify.nl.literal_locus import candidate_bindings, unique_binding
from hypo_verify.nl.repair import apply_blueprint_patch, build_diagnostic_slice
from tests.fixtures.nl.golden_blueprints import ALL

_PROMPT = ("Damped oscillator with A(0) = 8.0 mm. Claim: the amplitude never exceeds 5 mm for t in [3, 10] s.")


def _bp(window=("", ""), init="8.0"):
    payload = dict(ALL["trace2"][2])
    payload = {k: (list(v) if isinstance(v, list) else v) for k, v in payload.items()}
    payload["symbols"] = [dict(s, value_expr=init) if s["name"] == "A" else s for s in payload["symbols"]]
    payload["functionals"] = [dict(id="A_min", op="min", target="A", window_low=window[0], window_high=window[1])]
    return blueprint_from_wire(payload, mode="research")


def test_window_literals_map_to_empty_functional_window_only() -> None:
    bp = _bp(window=("", ""))
    start = _PROMPT.index("3, 10")
    cands = candidate_bindings(bp, _PROMPT, start, start + 1)
    assert {c.target for c in cands} == {"functionals:A_min.window_low", "functionals:A_min.window_high"}
    b = unique_binding(bp, _PROMPT, start, start + 1)
    assert b is not None and (b.target, b.value) == ("functionals:A_min.window_low", "3")


def test_initial_value_literal_maps_to_state_value_expr_when_empty() -> None:
    bp = _bp(init="")
    start = _PROMPT.index("8.0")
    b = unique_binding(bp, _PROMPT, start, start + 3)
    assert b is not None and b.target == "symbols:A.value_expr" and b.value == "8.0"
    assert unique_binding(_bp(init="8.0"), _PROMPT, start, start + 3) is None  # already filled: nothing to bind


def test_lost_literal_diagnostic_is_patchable_through_the_slice() -> None:
    bp = _bp(init="")
    fid = check_fidelity(bp, user_prompt=_PROMPT)
    lost = [d for d in fid.diagnostics if d.error_code == "E_NUMERIC_LITERAL_LOST" and d.offending_id == "8.0"]
    assert lost, [d.math_explanation for d in fid.diagnostics]
    assert "prompt context" in lost[0].math_explanation
    assert "set symbols:A.value_expr = 8.0" in lost[0].valid_options
    slc = build_diagnostic_slice(bp, lost, attempt_number=1)
    assert "symbols:A.value_expr" in slc.allowed_patch_targets and "root:8.0" not in slc.allowed_patch_targets
    patch = BlueprintPatch.model_validate(dict(
        patch_version="invar.patch.v1", residual_clarification=[],
        operations=[dict(op="replace", collection="symbols", target_id="A", field="value_expr", value_json='"8.0"')]))
    applied = apply_blueprint_patch(bp, patch, allowed_targets=slc.allowed_patch_targets, mode="research")
    assert applied.ok, applied.error
