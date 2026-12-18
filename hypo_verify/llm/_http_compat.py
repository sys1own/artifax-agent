"""Version-agnostic bridge between this package and the HTTP stack that the installed ``openai`` SDK binds.

``openai`` 1.x is built on ``httpx``; ``openai`` 3.x is built on ``httpx2``. The two ``Timeout`` classes are not
interchangeable, and handing an ``httpx.Timeout`` to an ``httpx2``-backed SDK raises
``TypeError: Invalid timeout: expected a number, None, a tuple or httpx2.Timeout``. Every OpenAI-SDK-backed adapter
therefore builds its timeouts, clients and exception handlers through this module instead of importing ``httpx``
directly. Plain-HTTP code (``ChatLLMClient``, model-list validation, literature search) keeps using ``httpx``
itself, because it never hands an object to the SDK; it only needs the exception tuples below so that a transport
fault from either backend is classified the same way.

The module imports nothing from ``ir``, ``nl``, ``research`` or ``server`` (layer DAG: ``llm`` is a leaf).
"""
from __future__ import annotations

import importlib
from functools import lru_cache
from typing import Any, Tuple, Type


def _optional(name: str):
    try:
        return importlib.import_module(name)
    except ImportError:
        return None


@lru_cache(maxsize=1)
def sdk_http_module():
    """The HTTP module (``httpx2`` or ``httpx``) that the installed ``openai`` SDK is built on."""
    base = _optional("openai._base_client")
    if base is not None:
        for name in ("httpx2", "httpx"):
            module = getattr(base, name, None)
            if module is not None and hasattr(module, "Timeout"):
                return module
    openai = _optional("openai")
    default_client = getattr(openai, "DefaultHttpxClient", None)
    for klass in getattr(default_client, "__mro__", ()):
        module = _optional(klass.__module__.split(".")[0])
        if module is not None and hasattr(module, "Timeout") and hasattr(module, "Client"):
            return module
    return importlib.import_module("httpx")


def sdk_http_backend() -> str:
    """Name of the HTTP backend the SDK uses (``"httpx2"`` or ``"httpx"``), for diagnostics and tests."""
    return sdk_http_module().__name__


def build_timeout(read: float, *, connect: float = 20.0, write: float | None = None, pool: float | None = None) -> Any:
    """A ``Timeout`` accepted by the installed SDK.

    ``read`` is the idle deadline: it bounds the wait for each chunk, not the total duration of a streamed
    response, so a long generation that keeps producing tokens is never cut off by a wall-clock cap.
    """
    write = read if write is None else write
    pool = read if pool is None else pool
    openai = _optional("openai")
    timeout_class = getattr(openai, "Timeout", None) or sdk_http_module().Timeout
    return timeout_class(connect=connect, read=read, write=write, pool=pool)


def default_sync_client(**kwargs: Any) -> Any:
    """A sync HTTP client of the kind the SDK expects (``openai.DefaultHttpxClient`` when available)."""
    openai = _optional("openai")
    factory = getattr(openai, "DefaultHttpxClient", None) or sdk_http_module().Client
    return factory(**kwargs)


def default_async_client(**kwargs: Any) -> Any:
    """Async counterpart of :func:`default_sync_client`."""
    openai = _optional("openai")
    factory = getattr(openai, "DefaultAsyncHttpxClient", None) or sdk_http_module().AsyncClient
    return factory(**kwargs)


def _collect(attr: str, *, include_openai: tuple[str, ...] = ()) -> Tuple[Type[BaseException], ...]:
    found: list[Type[BaseException]] = []
    for name in ("httpx", "httpx2"):
        module = _optional(name)
        klass = getattr(module, attr, None) if module is not None else None
        if isinstance(klass, type) and klass not in found:
            found.append(klass)
    openai = _optional("openai")
    for name in include_openai:
        klass = getattr(openai, name, None)
        if isinstance(klass, type) and klass not in found:
            found.append(klass)
    return tuple(found)


@lru_cache(maxsize=1)
def timeout_exceptions() -> Tuple[Type[BaseException], ...]:
    """Every exception class that means "the request timed out", across ``httpx``, ``httpx2`` and ``openai``."""
    return _collect("TimeoutException", include_openai=("APITimeoutError",))


@lru_cache(maxsize=1)
def transport_exceptions() -> Tuple[Type[BaseException], ...]:
    """Every transport-level failure (connect, read, protocol, timeout) across the supported backends."""
    return _collect("HTTPError", include_openai=("APIConnectionError", "APITimeoutError"))


@lru_cache(maxsize=1)
def status_exceptions() -> Tuple[Type[BaseException], ...]:
    """Exceptions that carry an HTTP status from the upstream API."""
    return _collect("__none__", include_openai=("APIStatusError",))


def is_timeout_error(exc: BaseException) -> bool:
    return isinstance(exc, timeout_exceptions())


def is_transport_error(exc: BaseException) -> bool:
    return isinstance(exc, transport_exceptions())
