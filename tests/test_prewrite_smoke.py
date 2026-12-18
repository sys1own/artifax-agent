"""PreWrite_Guard's smoke step runs on sealed inputs, not a synthetic buffer; early aborts and queries read right.

Zero LLM calls: every compile answer is authored and replayed through the real pipeline.
"""
from __future__ import annotations

import asyncio

import pytest

from hypo_verify.research.epistemic import incomplete_certificate
from hypo_verify.research.pipeline import _declared_initial_state, _sealed_inputs
from hypo_verify.research.report import render_meaningfulness_certificate
from hypo_verify.runtime.isolation import run_isolated_kernel_smoke
from hypo_verify.schemas.research import VerificationContract
from tests.audit.authored import claim, core, eq, q
from tests.test_capability_contract import _core_calls, _run_result

LEGACY = "No formal hypothesis was fabricated for this legacy run."

RATE_PROMPT = (
    r"In a consecutive first-order chemical reaction $A \to B \to C$ with initial reactant concentration "
    r"$C_0 = 2.0\ \text{mol/m}^3$, formation rate constant $k_1 = 0.6\ \mathrm{s}^{-1}$, and decay rate constant "
    r"$k_2 = 0.2\ \text{s}^{-1}$, the intermediate concentration as a function of residence time "
    r"$\tau \in [0.5, 10.0]\ \text{s}$ is $C_B = C_0 (k_1 / (k_1 - k_2)) (\exp(-k_2 \tau) - \exp(-k_1 \tau))$. "
    r"Does the intermediate concentration satisfy $C_B \le 1.25\ \text{mol/m}^3$ for all residence times "
    r"$\tau \in [0.5, 10.0]\ \text{s}$?"
)


def _rate_case() -> tuple[str, dict]:
    quote = RATE_PROMPT[RATE_PROMPT.index("Does the intermediate"):]
    return RATE_PROMPT, core(
        scientific_domain="PHYSICS_THERMO", problem_summary="consecutive reaction", archetype_hint="PARAM_SWEEP",
        quantities=[q("C_0", "mol/m^3", "parameter", "2.0"), q("k_1", "1/s", "parameter", "0.6"),
                    q("k_2", "1/s", "parameter", "0.2"), q("tau", "s", "sweep_param", "", low="0.5", high="10.0"),
                    q("C_B", "mol/m^3", "observable")],
        equations=[eq("f", "algebraic_explicit", "C_B", "C_0 * (k_1 / (k_1 - k_2)) * (exp(-k_2 * tau) - exp(-k_1 * tau))")],
        claims=[claim("C_B", "<=", "1.25", quote, "mol/m^3", quantifier="forall_domain", time_scope="none")])


def _log_case() -> tuple[str, dict]:
    quote = "Does there exist j in [100, 9000] with P >= 2600"
    prompt = (f"With V = 1.2 - 0.06 * ln(j / 10) - j * 0.00005 + 0.05 * ln(1 - j / 10000) and P = V * j. {quote}?")
    return prompt, core(
        scientific_domain="PHYSICS_THERMO", problem_summary="fuel cell power", archetype_hint="PARAM_SWEEP",
        quantities=[q("j", "1", "sweep_param", "", low="100", high="9000"), q("V", "1", "observable"), q("P", "1", "observable")],
        equations=[eq("fv", "algebraic_explicit", "V", "1.2 - 0.06 * ln(j / 10) - j * 0.00005 + 0.05 * ln(1 - j / 10000)"),
                   eq("fp", "algebraic_explicit", "P", "V * j")],
        claims=[claim("P", ">=", "2600", quote, "1", quantifier="exists_domain", time_scope="none")])


def _run(case: tuple[str, dict]):
    return asyncio.run(_run_result(case[0], _core_calls(case[1])))


@pytest.mark.serial
@pytest.mark.parametrize("case, mode", [
    (_rate_case, "DUAL_MODE2B_UNIVERSAL_INTERVAL"),
    (_log_case, "DUAL_MODE2A_EXISTENCE_WITNESS"),
])
def test_a_model_only_defined_inside_its_domain_passes_the_guard_and_is_certified(case, mode):
    result = _run(case())
    certificate = result.meaningfulness_certificate
    assert result.epistemic_verdict == "VERIFIED_DISCOVERY", getattr(certificate, "failure_reason", certificate)
    assert certificate.positive_certificate.mode == mode
    for query in result.blueprint.search_queries:
        assert not {"text", "mathrm"} & set(query.lower().split()), query


@pytest.mark.serial
def test_an_in_domain_singularity_still_fails_closed_and_keeps_its_hypothesis(monkeypatch):
    """The compiler's preflight already refuses a pole inside the box, so the pole is planted in the sealed kernel:
    1 / (C_0 - 2) with C_0 = 2 on the sealed initial state."""
    from hypo_verify.research import pipeline

    inject = pipeline.inject_intrinsics
    monkeypatch.setattr(pipeline, "inject_intrinsics",
                        lambda code: inject(code.rstrip() + "\n    buf.data[4] = 1.0 / (buf.data[0] - 2.0)\n"))
    result = _run(_rate_case())
    reason = result.meaningfulness_certificate.failure_reason
    assert result.epistemic_verdict == "INCONCLUSIVE_UNVERIFIED"
    assert reason.startswith("PreWrite_Guard python_smoke") and "ZeroDivisionError" in reason, reason
    assert LEGACY not in result.report and "sealed hypothesis was not evaluated" in result.report


def test_a_run_without_a_sealed_hypothesis_keeps_the_legacy_wording():
    certificate = incomplete_certificate("planning_x", "a question", "PLANNING_VALIDATION_FAILED")
    assert LEGACY in render_meaningfulness_certificate(certificate)
    assert LEGACY not in render_meaningfulness_certificate(certificate, sealed_hypothesis=True)


def _kernel(body: str) -> str:
    return f"import math\n\ndef simulation_step(buf, dt):\n{body}\n"


def test_the_smoke_step_uses_the_seeded_values():
    kernel = _kernel("    buf.data[2] = math.log(buf.data[0] / 10.0) + math.log(1.0 - buf.data[0] / buf.data[1])")
    assert run_isolated_kernel_smoke(kernel, initial_state=[4550.0, 10000.0])["ok"]
    with pytest.raises(RuntimeError, match="ValueError"):  # nothing sealed: the uniform placeholder gives ln(1 - 0.5 / 0.5)
        run_isolated_kernel_smoke(kernel)


@pytest.mark.parametrize("body, seed, error", [
    ("    buf.data[1] = 1.0 / (buf.data[0] - 1.0)", [1.0], "ZeroDivisionError"),
    ("    buf.data[1] = math.log(buf.data[0])", [-1.0], "ValueError"),
    ("    buf.data[1] = buf.data[0] * buf.data[0]", [1e200], "non-finite"),
    ("    buf.data[1] = undefined_name", [1.0], "NameError"),
])
def test_a_real_error_on_sealed_inputs_is_rejected(body, seed, error):
    with pytest.raises(RuntimeError, match=error):
        run_isolated_kernel_smoke(_kernel(body), initial_state=seed, validate_ast=False)


class _Blueprint:
    variable_map = {"x": 0, "k": 1, "a": 2, "y": 3}
    ihcg_evidence = {"domain": {"a": [2.0, 4.0]}, "evidence": {"control_values": {"k": 0.25}, "claim_bounds": {}}}


def test_slots_the_contract_leaves_out_are_seeded_from_the_sealed_evidence():
    contract = VerificationContract(contract_id="c", target_backend="cpp", initial_state=[7.0],
                                    invariants=[{"variable_name": "y", "assertion": "state[3] <= 1"}])
    assert _sealed_inputs(contract, _Blueprint()) == [7.0, 0.25, 3.0, None]
    assert _declared_initial_state(contract, _Blueprint()) == [7.0, 0.25, 3.0, 0.0]
    assert _sealed_inputs(None, _Blueprint()) == [None, 0.25, 3.0, None]
