"""Provider-error classification and retry (Layer 3, zero LLM): never bill a request that provably never left the host.

The embedded Falsum client reconciles every failed wire request as PROVIDER_ERROR at the prompt estimate (it cannot know
whether bytes reached the provider). A *connection* failure (refused connection, proxy failure, DNS error) is the one class
where nothing was sent, so the outer agent refunds it and retries with bounded exponential backoff instead of crashing the
worker or burning budget (audit v1 P0-4 / P2-5).
"""
from __future__ import annotations

import re
import time
from typing import Any, Callable, Iterable, TypeVar

__all__ = ["is_unsent_connection_text", "is_unsent_connection_error", "backoff_seconds", "retry_unsent", "MAX_CONNECTION_RETRIES"]

T = TypeVar("T")
MAX_CONNECTION_RETRIES = 2
_UNSENT = re.compile(r"(APIConnectionError|ConnectError|ProxyError|Connection error|Name or service not known|"
                     r"Temporary failure in name resolution|Connection refused|ConnectTimeout)", re.I)
_AMBIGUOUS = re.compile(r"(APITimeoutError|ReadTimeout|timed out|idle timeout|RemoteProtocolError|ReadError)", re.I)


def _chain(exc: BaseException) -> Iterable[BaseException]:
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        yield cur
        cur = cur.__cause__ or cur.__context__


def is_unsent_connection_error(exc: BaseException) -> bool:
    """True only for a transport failure that happened before any request bytes could reach the provider."""
    for e in _chain(exc):
        status = getattr(e, "status_code", None)
        if status is not None:
            return False  # an HTTP status means the provider answered: the request was received (and billed)
        text = f"{type(e).__name__}: {e}"
        if _AMBIGUOUS.search(text) and not re.search(r"ConnectTimeout", text):
            return False
    return any(_UNSENT.search(f"{type(e).__name__}: {e}") for e in _chain(exc))


def backoff_seconds(attempt: int) -> float:
    return min(1.0 * (2 ** attempt), 8.0)


def retry_unsent(call: Callable[[], T], *, on_failure: Callable[[BaseException], None],
                 retries: int = MAX_CONNECTION_RETRIES) -> T:
    """Run `call`; on a provably-unsent connection error call `on_failure(exc)` (refund) and retry with backoff."""
    attempt = 0
    while True:
        try:
            return call()
        except Exception as exc:  # noqa: BLE001 - classification decides whether this is retried
            if not is_unsent_connection_error(exc):
                raise
            on_failure(exc)
            if attempt >= retries:
                raise
            sleep(backoff_seconds(attempt))  # module-level patch point
            attempt += 1


def is_unsent_connection_text(message: str | None) -> bool:
    """Same classification for an error already flattened to text (structured calls return it in `StructuredResult.error`)."""
    text = message or ""
    if re.search(r"HTTP \d{3}", text):
        return False
    if _AMBIGUOUS.search(text) and not re.search(r"ConnectTimeout", text):
        return False
    return bool(_UNSENT.search(text))


# patch point for tests (never sleeps for real in the offline suite)
sleep = time.sleep
