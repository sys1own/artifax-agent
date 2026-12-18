"""Sprint 0 prerequisite regression tests (S0.2, S0.3, S0.6-S0.13)."""
from __future__ import annotations

import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from hypo_verify import _native


def test_s02_deep_and_oversized_expr_survives_in_subprocess() -> None:
    code = r"""
import json
from hypo_verify import _native

for fn in (
    lambda: _native.py_expr_parse("(" * 700 + "x" + ")" * 700, "formal"),
    lambda: _native.py_expr_parse("x + " * 10000 + "1", "formal"),
    lambda: _native.py_expr_canonicalize("{" * 400 + "}" * 400),
    lambda: _native.py_expr_render("{" * 400 + "}" * 400, "formal"),
    lambda: _native.py_check_algebraic_equivalence("(" * 300 + "+ x 1" + ")" * 300, "x"),
):
    try:
        fn()
    except ValueError:
        pass
    else:
        raise AssertionError("Expected ValueError for deep/oversized input")
print("SURVIVED")
"""
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Subprocess crashed or failed: {proc.stderr}"
    assert "SURVIVED" in proc.stdout


def test_s03_advertised_functions_and_boolean_guards_parse() -> None:
    from hypo_verify.ir.function_registry import FUNCTION_REGISTRY, prompt_function_vocabulary

    vocab = prompt_function_vocabulary()
    assert "implies" not in vocab

    for fn in vocab:
        spec = FUNCTION_REGISTRY[fn]
        if fn in ("if", "if_then_else"):
            expr = "if(x > 0 and x < 10, 1.0, 0.0)"
        elif fn == "rand_binomial":
            expr = "rand_binomial(16, x)"  # n is an integer literal; p is any dimensionless expression
        elif spec.is_stochastic:
            expr = f"{fn}()"
        elif spec.min_arity == 1:
            expr = f"{fn}(x)"
        elif spec.min_arity == 2:
            expr = f"{fn}(x, y)"
        elif spec.min_arity == 3:
            expr = f"{fn}(x, y, z)"
        else:
            continue
        parsed = json.loads(_native.py_parse_sci_expr(expr))
        assert isinstance(parsed, dict), f"Failed to parse advertised function {fn}: {expr}"

    # Chained & compound boolean guard in if()
    guard_expr = "if(10 <= t and t < 30, 2.4, 0.5)"
    parsed_guard = json.loads(_native.py_parse_sci_expr(guard_expr))
    assert parsed_guard["kind"] == "if_then_else"


def test_s06_horizon_reconciled_in_model_time_unit() -> None:
    from hypo_verify.research.claim_ledger import extract_claim_ledger, reconcile_si_horizon

    ledger = extract_claim_ledger("Simulate A(t) over 60 min.")
    assert ledger.duration_si_s == pytest.approx(3600.0)
    dt_min, steps_min = reconcile_si_horizon(ledger, 0.1, 200, time_unit_scale_s=60.0)
    assert dt_min * steps_min == pytest.approx(60.0, rel=1e-6)

    dt_s, steps_s = reconcile_si_horizon(ledger, 0.1, 200, time_unit_scale_s=1.0)
    assert dt_s * steps_s == pytest.approx(3600.0, rel=1e-6)


def test_s07_temporal_scope_catches_remains_for_all_t() -> None:
    from hypo_verify.ir.provenance import bind_obligation_provenance, check_bound_temporal_scope

    prompt = "Claim: A(t) remains >= 4.0 mM for all t in [0, 60] s."
    ob = bind_obligation_provenance(
        prompt,
        {
            "id": "ob_1",
            "expression": "A >= 4.0",
            "provenance": {
                "origin": "USER_PROMPT",
                "quote": "A(t) remains >= 4.0 mM for all t in [0, 60] s",
                "thresholds": ["4.0"],
            },
        },
        question_kind="UNIVERSAL",
    )
    assert ob["obligation_class"] == "HYPOTHESIS_TARGET"
    diags = check_bound_temporal_scope(prompt, [ob], {})
    assert any(d["code"] == "CLAIM_TEMPORAL_SCOPE_UNBOUND" for d in diags)


def test_s08_state_family_rejects_attribute_traversal() -> None:
    from hypo_verify.ir.state_family import BoundarySpec, StateFamily, expand_state_family

    fam = StateFamily(
        name="u",
        shape=[3],
        length_symbols=["L"],
        coordinate_symbols=["x"],
        initial_text="().__class__.__bases__[0]",
        rhs_text="lap(u)",
        boundaries=[
            BoundarySpec(axis=0, side="LOW", kind="DIRICHLET", value_text="0.0"),
            BoundarySpec(axis=0, side="HIGH", kind="DIRICHLET", value_text="0.0"),
        ],
    )
    with pytest.raises(ValueError, match="STATE_FAMILY_UNSAFE_EXPR"):
        expand_state_family(fam, length_values={"L": 1.0})




def test_s10_his_rejects_unsafe_integers() -> None:
    assert _native.py_jcs_canonicalize(json.dumps({"n": 9007199254740991})) == '{"n":9007199254740991}'
    with pytest.raises(ValueError, match="safe range"):
        _native.py_jcs_canonicalize(json.dumps({"n": 9007199254740992}))
    with pytest.raises(ValueError, match="safe range"):
        _native.py_jcs_canonicalize(json.dumps({"n": -9007199254740992}))


def test_s11_deepseek_retry_records_telemetry_per_wire_request() -> None:
    from hypo_verify.config import Tier
    from hypo_verify.llm.deepseek import DeepSeekChatClient
    from hypo_verify.llm.telemetry import llm_telemetry_scope

    calls = [
        SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"a": 1', reasoning_content=""), finish_reason="length")],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, prompt_cache_hit_tokens=0),
        ),
        SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"a": 1}', reasoning_content=""), finish_reason="stop")],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=8, prompt_cache_hit_tokens=0),
        ),
    ]
    wire_count = 0

    class FakeCompletions:
        def create(self, **kwargs):
            nonlocal wire_count
            resp = calls[wire_count]
            wire_count += 1
            return resp

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
    client = DeepSeekChatClient(api_key="test", model="deepseek-chat", tier=Tier.FAST, client=fake_client)

    with llm_telemetry_scope("s11_test") as sess:
        out = client.generate([{"role": "user", "content": "json"}], max_tokens=256)
        assert out == '{"a": 1}'
        assert wire_count == 2
        assert sess.summary()["total_calls"] == 2

