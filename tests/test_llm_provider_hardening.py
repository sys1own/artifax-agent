"""Provider-layer hardening: structured errors, retries, validation, persistence."""
from __future__ import annotations

import json
import logging
import os
import stat
import sys
import types
from pathlib import Path

import pytest

httpx = pytest.importorskip("httpx")

import hypo_verify
from hypo_verify.config import (
    Tier,
    detect_llm_from_env,
    load_persisted_state,
    persist_config,
    resolve_tier_model,
)
from hypo_verify.llm import clients as clients_mod
from hypo_verify.llm import errors as errors_mod
from hypo_verify.llm.clients import ChatLLMClient
from hypo_verify.llm.errors import LLMProviderError, clear_last_llm_error, get_last_llm_error
from hypo_verify.llm.validate import validate_provider

SECRET = "AIza" + "SyD-secret-test-key-0123456789"  # synthetic value, split so secret scanners ignore it
SK_SECRET = "sk-" + "supersecretkey0123456789abcdef"  # synthetic value

GOOGLE_400 = [{
    "error": {
        "code": 400,
        "message": "Model gemini-9-ultra is not found for API version v1beta.",
        "status": "INVALID_ARGUMENT",
    }
}]


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch, tmp_path):
    for var in (
        "GEMINI_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "OPENROUTER_API_KEY",
        "INVAR_API_KEY", "INVAR_LLM_PROVIDER", "INVAR_LLM_TIER_FAST", "INVAR_LLM_TIER_REASONING", "INVAR_PERSIST_KEY",
        "HYPO_API_KEY", "HYPO_LLM_PROVIDER", "HYPO_LLM_TIER_FAST", "HYPO_LLM_TIER_REASONING",
        "GEMINI_MODEL_FAST", "GEMINI_MODEL_REASONING", "DEEPSEEK_MODEL_FAST",
        "DEEPSEEK_MODEL_REASONING", "HYPO_PERSIST_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HYPO_CONFIG_PATH", str(tmp_path / "config.json"))
    monkeypatch.setattr(errors_mod, "sleep", lambda s: None)
    clients_mod._STRIPPED_OPTIONAL_PARAMS.clear()
    clear_last_llm_error()
    yield
    clear_last_llm_error()


def _chat_client(handler, provider="gemini", model="gemini-3.8-flash", api_key=SECRET):
    return ChatLLMClient(provider, model, api_key=api_key, transport=httpx.MockTransport(handler))


def _ok_body(text="hi"):
    return {"choices": [{"message": {"content": text}}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}}


def _models_client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))




# (1) Google-style 400 body surfaces upstream_message in the structured error + /api/status


# (2) not_configured vs provider_error


# (3) validate_provider: success, invalid key, auto-pick, explicit-override warning
def test_validate_provider_success_strips_models_prefix():
    def handler(request):
        assert request.url.path == "/v1beta/openai/models"
        return httpx.Response(200, json={"data": [
            {"id": "models/gemini-3.8-flash"}, {"id": "models/gemini-3.1-pro-preview"},
        ]})

    verdict = validate_provider("gemini", SECRET, client=_models_client(handler))
    assert verdict["valid"] is True
    assert verdict["models"] == ["gemini-3.8-flash", "gemini-3.1-pro-preview"]
    assert verdict["tier_models"] == {"fast": "gemini-3.8-flash", "reasoning": "gemini-3.1-pro-preview"}
    assert verdict["warnings"] == []


def test_validate_provider_invalid_key():
    def handler(request):
        return httpx.Response(400, json=[{"error": {"code": 400, "message": "API key not valid. Please pass a valid API key."}}])

    verdict = validate_provider("gemini", SECRET, client=_models_client(handler))
    assert verdict["valid"] is False
    assert "API key not valid" in verdict["error"]
    assert "HTTP 400" in verdict["error"]


def test_validate_provider_auto_picks_missing_default():
    def handler(request):
        return httpx.Response(200, json={"data": [{"id": "models/gemini-3.6-flash"}, {"id": "models/gemini-pro-latest"}]})

    verdict = validate_provider("gemini", SECRET, client=_models_client(handler))
    assert verdict["tier_models"] == {"fast": "gemini-3.6-flash", "reasoning": "gemini-pro-latest"}
    assert verdict["auto_picked"] == {"fast": "gemini-3.6-flash", "reasoning": "gemini-pro-latest"}
    assert any("auto-selected 'gemini-3.6-flash'" in w for w in verdict["warnings"])


def test_validate_provider_explicit_override_missing_warns_with_suggestions():
    def handler(request):
        return httpx.Response(200, json={"data": [{"id": "models/gemini-3.8-flash"}, {"id": "models/gemini-3.1-pro-preview"}]})

    verdict = validate_provider("gemini", SECRET, tier_overrides={"fast": "gemini-nope"},
                                client=_models_client(handler))
    assert verdict["tier_models"]["fast"] == "gemini-nope"  # never silently replaced
    assert "fast" not in verdict["auto_picked"]
    warning = next(w for w in verdict["warnings"] if "gemini-nope" in w)
    assert "suggestions: gemini-3.8-flash" in warning


# (4) key-format mismatch warning (soft, not blocking)
def test_key_format_mismatch_warning():
    def handler(request):
        return httpx.Response(200, json={"data": [{"id": "gemini-3.8-flash"}]})

    verdict = validate_provider("gemini", SK_SECRET, client=_models_client(handler))
    assert verdict["valid"] is True
    assert any("does not match provider 'gemini'" in w and "AIza" in w for w in verdict["warnings"])

    ok = validate_provider("gemini", SECRET, client=_models_client(handler))
    assert not any("does not match" in w for w in ok["warnings"])


# (5) unsupported-parameter 400 -> retry once without optional params; other 4xx no retry
def test_unsupported_param_retries_once_without_sampling_params():
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append(body)
        if "temperature" in body:
            return httpx.Response(400, json={"error": {"message": "Unsupported parameter: 'temperature' is not supported with this model."}})
        return httpx.Response(200, json=_ok_body("stripped"))

    client = _chat_client(handler)
    assert client.generate([{"role": "user", "content": "x"}]) == "stripped"
    assert len(seen) == 2
    assert "temperature" in seen[0] and "top_p" in seen[0]
    assert "temperature" not in seen[1] and "top_p" not in seen[1]
    # Remembered for this provider+model: next call strips preemptively.
    client.generate([{"role": "user", "content": "y"}])
    assert len(seen) == 3 and "temperature" not in seen[2]


def test_other_4xx_not_retried():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(404, json={"error": {"message": "model not found"}})

    with pytest.raises(LLMProviderError) as info:
        _chat_client(handler).generate([{"role": "user", "content": "x"}])
    assert len(calls) == 1
    assert info.value.status_code == 404 and info.value.retryable is False
    assert info.value.upstream_message == "model not found"


# (6) 429/5xx retried with backoff (sleep patched)
def test_429_and_5xx_retry_with_backoff(monkeypatch):
    sleeps = []
    monkeypatch.setattr(errors_mod, "sleep", lambda s: sleeps.append(s))
    responses = iter([
        httpx.Response(429, json={"error": {"message": "rate limited"}}),
        httpx.Response(503, json={"error": {"message": "overloaded"}}),
        httpx.Response(200, json=_ok_body("finally")),
    ])
    assert _chat_client(lambda r: next(responses)).generate([{"role": "user", "content": "x"}]) == "finally"
    assert len(sleeps) == 2 and sleeps[1] > sleeps[0] * 1.2 - 0.25


def test_retry_gives_up_after_two_retries(monkeypatch):
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(500, json={"error": {"message": "boom"}})

    with pytest.raises(LLMProviderError) as info:
        _chat_client(handler).generate([{"role": "user", "content": "x"}])
    assert len(calls) == 3
    assert info.value.retryable is True


def test_timeout_is_retryable():
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, json=_ok_body("ok"))

    assert _chat_client(handler).generate([{"role": "user", "content": "x"}]) == "ok"
    assert len(calls) == 2


def test_deepseek_sdk_errors_map_to_provider_error(monkeypatch):
    openai = pytest.importorskip("openai")
    from hypo_verify.llm.deepseek import DeepSeekChatClient

    request = httpx.Request("POST", "https://api.deepseek.com/chat/completions")
    response = httpx.Response(400, request=request, json={"error": {"message": "Model Not Exist"}})
    exc = openai.BadRequestError("Error code: 400", response=response, body={"error": {"message": "Model Not Exist"}})

    class _Completions:
        calls = 0

        def create(self, **kwargs):
            _Completions.calls += 1
            raise exc

    fake = types.SimpleNamespace(chat=types.SimpleNamespace(completions=_Completions()))
    client = DeepSeekChatClient(tier=Tier.FAST, api_key=SK_SECRET, client=fake)
    with pytest.raises(LLMProviderError) as info:
        client.generate([{"role": "user", "content": "x"}])
    assert info.value.status_code == 400
    assert info.value.upstream_message == "Model Not Exist"
    assert _Completions.calls == 1  # 4xx: no retry


# (7) persistence round-trip, 0600 perms, env auto-detection
def test_persistence_round_trip_and_permissions(tmp_path, monkeypatch):
    path = tmp_path / "nested" / "config.json"
    persist_config("deepseek", tier_overrides={"fast": "deepseek-flash", "reasoning": ""},
                   api_key=SK_SECRET, path=path)
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    raw = path.read_text(encoding="utf-8")
    assert SK_SECRET not in raw  # key not persisted by default
    loaded = load_persisted_state(path)
    assert loaded["provider"] == "deepseek"
    assert loaded["tier_models"] == {"deepseek": {"fast": "deepseek-flash"}}
    assert loaded["api_key"] is None
    assert resolve_tier_model("deepseek", Tier.FAST, file_config=json.loads(raw)) == "deepseek-flash"

    monkeypatch.setenv("HYPO_PERSIST_KEY", "1")
    persist_config("deepseek", api_key=SK_SECRET, path=path)
    assert load_persisted_state(path)["api_key"] == SK_SECRET
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_env_auto_detection(monkeypatch):
    assert detect_llm_from_env() == {"provider": None, "api_key": None}
    monkeypatch.setenv("DEEPSEEK_API_KEY", SK_SECRET)
    assert detect_llm_from_env() == {"provider": "deepseek", "api_key": SK_SECRET}
    monkeypatch.setenv("GEMINI_API_KEY", SECRET)
    assert detect_llm_from_env()["provider"] is None  # ambiguous without HYPO_LLM_PROVIDER
    monkeypatch.setenv("HYPO_LLM_PROVIDER", "gemini")
    assert detect_llm_from_env() == {"provider": "gemini", "api_key": SECRET}




# (8) keys never appear in responses, logs, or exception strings


# (9) UI does not send tier_overrides; env tier overrides take effect






# (10) _native_status false positive (namespace-package crate dir)






