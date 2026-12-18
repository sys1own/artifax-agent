"""Falsum (Falsum Validator): a physics and technology hypothesis falsifier / verifier."""
from __future__ import annotations

__version__ = "0.1.0"

__all__ = ["__version__", "EpistemicVerdict"]


def __getattr__(name: str):
    if name == "EpistemicVerdict":
        from .research.meaningfulness import EpistemicVerdict

        return EpistemicVerdict
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
