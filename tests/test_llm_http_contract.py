"""Contract tests: the real OpenAI SDK + our DeepSeek adapter against a loopback HTTP server.

Regression for ``TypeError: Invalid timeout: expected a number, None, a tuple or httpx2.Timeout, got httpx.Timeout``:
``openai`` 3.x is built on ``httpx2`` while ``openai`` 1.x is built on ``httpx``. Nothing here mocks ``OpenAI(...)``;
the SDK is constructed and driven exactly as in production, against ``127.0.0.1`` on an ephemeral port, so the test
fails on any SDK/HTTP-stack combination the adapter does not support.
"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

openai = pytest.importorskip("openai")

from hypo_verify.config import Tier
from hypo_verify.llm import _http_compat as http_compat
from hypo_verify.llm import errors as errors_mod
from hypo_verify.llm.deepseek import DeepSeekChatClient
from hypo_verify.llm.errors import LLMProviderError, clear_last_llm_error

DUMMY_KEY = "dummy-" + "key-for-loopback-only"


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # silence
        pass

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        self.server.requests.append(body)
        if self.server.mode == "hang":
            time.sleep(self.server.hang_s)
        usage = {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}
        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            for piece in ("lo", "op", "back"):
                chunk = {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "m",
                         "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}]}
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            final = {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "m",
                     "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": usage}
            self.wfile.write(f"data: {json.dumps(final)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            self.close_connection = True
            return
        payload = json.dumps({
            "id": "c1", "object": "chat.completion", "created": 1, "model": "m",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "loopback"}, "finish_reason": "stop"}],
            "usage": usage}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


@pytest.fixture()
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    httpd.requests = []
    httpd.mode = "ok"
    httpd.hang_s = 1.5
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=5)


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch):
    monkeypatch.setattr(errors_mod, "sleep", lambda _s: None)  # no real backoff sleeping
    clear_last_llm_error()
    yield
    clear_last_llm_error()


def _base(server) -> str:
    return f"http://127.0.0.1:{server.server_address[1]}/v1"


def test_sdk_accepts_the_timeout_built_by_the_compat_layer():
    timeout = http_compat.build_timeout(90.0, connect=20.0)
    client = openai.OpenAI(api_key=DUMMY_KEY, base_url="http://127.0.0.1:9/v1", timeout=timeout, max_retries=0)
    assert client.with_options(timeout=http_compat.build_timeout(5.0, connect=2.0)) is not None
    assert http_compat.sdk_http_backend() in {"httpx", "httpx2"}


def test_compat_exception_tuples_cover_every_installed_backend():
    names = {t.__module__.split(".")[0] for t in http_compat.transport_exceptions()}
    assert "httpx" in names and "openai" in names
    assert openai.APITimeoutError in http_compat.timeout_exceptions()
    assert openai.APIConnectionError in http_compat.transport_exceptions()
    assert openai.APIStatusError in http_compat.status_exceptions()
    backend = http_compat.sdk_http_module()
    assert backend.TimeoutException in http_compat.timeout_exceptions()
    assert backend.HTTPError in http_compat.transport_exceptions()


def test_streaming_completion_through_real_sdk(server):
    client = DeepSeekChatClient(tier=Tier.FAST, api_key=DUMMY_KEY, model="m", base_url=_base(server))
    text = client.generate([{"role": "user", "content": "ping"}], max_tokens=32, thinking=False)
    assert text == "loopback"
    assert server.requests and server.requests[0]["stream"] is True


def test_non_streaming_completion_through_real_sdk(server):
    sdk = openai.OpenAI(api_key=DUMMY_KEY, base_url=_base(server), timeout=http_compat.build_timeout(30.0), max_retries=0)
    client = DeepSeekChatClient(tier=Tier.FAST, api_key=DUMMY_KEY, model="m", base_url=_base(server), client=sdk)
    text = client.generate([{"role": "user", "content": "ping"}], max_tokens=32, thinking=False)
    assert text == "loopback"
    assert server.requests and not server.requests[0].get("stream")


def test_read_timeout_is_translated_and_retried_a_bounded_number_of_times(server, monkeypatch):
    monkeypatch.setenv("HYPO_DEEPSEEK_IDLE_TIMEOUT", "0.3")
    server.mode = "hang"
    client = DeepSeekChatClient(tier=Tier.FAST, api_key=DUMMY_KEY, model="m", base_url=_base(server))
    started = time.monotonic()
    with pytest.raises(LLMProviderError) as exc:
        client.generate([{"role": "user", "content": "ping"}], max_tokens=32, thinking=False)
    assert time.monotonic() - started < 30.0
    assert exc.value.retryable is True
    assert "timed out" in str(exc.value).lower() or "timeout" in str(exc.value).lower()
    assert "Invalid timeout" not in str(exc.value)
    assert len(server.requests) == 3  # one attempt plus two bounded retries


def test_connection_failure_maps_to_retryable_provider_error():
    client = DeepSeekChatClient(tier=Tier.FAST, api_key=DUMMY_KEY, model="m", base_url="http://127.0.0.1:9/v1")
    with pytest.raises(LLMProviderError) as exc:
        client.generate([{"role": "user", "content": "ping"}], max_tokens=8, thinking=False)
    assert exc.value.retryable is True
    assert "Invalid timeout" not in str(exc.value)
