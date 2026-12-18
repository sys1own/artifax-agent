"""Optional pre-flight budget hook for every outbound LLM HTTP request (SAFE_SEAM_EXTENDED, layer: llm leaf).

An embedding host (artifax-agent) injects any object with the duck-typed protocol

    reserve(*, scope, cycle_id, model_id, prompt_tokens_est, max_output_tokens) -> reservation_id
    reconcile(reservation_id, *, actual_input_tokens, actual_output_tokens, status) -> None

through :func:`budget_hook_scope` (or the ``budget_hook=`` argument of the clients and of
``call_structured_llm``). ``reserve`` runs strictly before any socket is opened; whatever it raises (the host's
``BudgetExceededAbort``) marks the scope aborted, so every later request in the same scope is refused locally with zero
network traffic. With no hook installed every call behaves exactly as before (existing Falsum callers are unchanged).

This module imports nothing from ``ir``, ``nl``, ``research`` or any embedding host: ``hypo_verify`` never imports
``artifax_agent``.
"""
from __future__ import annotations

import contextlib
import contextvars
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Optional, Protocol, TypeVar, runtime_checkable

T = TypeVar("T")


@runtime_checkable
class BudgetHookProtocol(Protocol):
    def reserve(self, *, scope: str, cycle_id: int, model_id: str, prompt_tokens_est: int,
                max_output_tokens: int) -> str: ...

    def reconcile(self, reservation_id: str, *, actual_input_tokens: int, actual_output_tokens: int,
                  status: str) -> None: ...


class BudgetScopeAborted(Exception):
    """Raised locally (no request is sent) once a scope's hook has denied a reservation."""

    def __init__(self, cause: BaseException) -> None:
        super().__init__(f"budget scope aborted: {cause}")
        self.cause = cause


@dataclass
class BudgetScopeState:
    hook: Any
    scope: str = "FALSUM_MODE_A"
    cycle_id: int = 0
    aborted: bool = False
    abort_exc: Optional[BaseException] = None
    reservations: list[str] = field(default_factory=list)
    requests_sent: int = 0
    requests_refused: int = 0


_ACTIVE: contextvars.ContextVar[Optional[BudgetScopeState]] = contextvars.ContextVar("hypo_budget_scope", default=None)


def current_budget_scope() -> Optional[BudgetScopeState]:
    return _ACTIVE.get()


@contextlib.contextmanager
def budget_hook_scope(hook: Any, *, scope: str = "FALSUM_MODE_A", cycle_id: int = 0) -> Iterator[BudgetScopeState]:
    """Install `hook` for every LLM request made in this context (threads started via asyncio.to_thread inherit it)."""
    state = BudgetScopeState(hook=hook, scope=scope, cycle_id=cycle_id)
    token = _ACTIVE.set(state)
    try:
        yield state
    finally:
        _ACTIVE.reset(token)


def estimate_prompt_tokens(messages: Any) -> int:
    """Conservative token estimate (chars / 3, never below 1): over-reserving is safe, under-reserving is not."""
    chars = 0
    for m in messages or ():
        content = m.get("content") if isinstance(m, dict) else m
        chars += len(str(content or ""))
    return max(1, chars // 3 + 8 * len(messages or ()))


def guarded_request(model_id: str, messages: Any, max_output_tokens: int, send: Callable[[], T],
                    usage_of: Callable[[T], tuple[int, int]], *, hook: Any = None) -> T:
    """Reserve -> send -> reconcile around exactly one HTTP request. Without a hook this is just ``send()``."""
    state = _ACTIVE.get()
    if hook is not None and (state is None or state.hook is not hook):
        state = BudgetScopeState(hook=hook, scope=getattr(hook, "default_scope", "FALSUM_MODE_A"))
    if state is None:
        return send()
    if state.aborted:
        state.requests_refused += 1
        raise BudgetScopeAborted(state.abort_exc or RuntimeError("aborted"))
    try:
        rid = state.hook.reserve(scope=state.scope, cycle_id=state.cycle_id, model_id=model_id,
                                 prompt_tokens_est=estimate_prompt_tokens(messages), max_output_tokens=int(max_output_tokens))
    except BaseException as exc:  # the host's BudgetExceededAbort (or an unknown-price error): fail closed, no request
        state.aborted = True
        state.abort_exc = exc
        state.requests_refused += 1
        raise
    state.reservations.append(rid)
    state.requests_sent += 1
    try:
        result = send()
    except BaseException:
        # The request may have reached the provider: charge the prompt estimate, never zero.
        state.hook.reconcile(rid, actual_input_tokens=estimate_prompt_tokens(messages), actual_output_tokens=0,
                             status="PROVIDER_ERROR")
        raise
    try:
        tin, tout = usage_of(result)
    except Exception:  # noqa: BLE001 - usage missing: charge the worst case that was reserved
        tin, tout = estimate_prompt_tokens(messages), int(max_output_tokens)
    state.hook.reconcile(rid, actual_input_tokens=int(tin), actual_output_tokens=int(tout), status="COMMITTED")
    return result


def usage_from_openai_dict(data: Any) -> tuple[int, int]:
    usage = (data or {}).get("usage") or {}
    return int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)


def usage_from_sdk_response(response: Any) -> tuple[int, int]:
    usage = getattr(response, "usage", None)
    if usage is None:
        raise ValueError("no usage")
    return int(getattr(usage, "prompt_tokens", 0) or 0), int(getattr(usage, "completion_tokens", 0) or 0)
