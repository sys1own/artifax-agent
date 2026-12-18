"""Artifax Web Workspace package (Layer 5). Import-light: never imports FastAPI at module load."""
from __future__ import annotations

from typing import Any

__all__ = ["create_app"]


def create_app(*args: Any, **kwargs: Any) -> Any:
    """Lazy factory wrapper so importing `artifax_agent.web` never pulls in FastAPI."""
    from .server import create_app as _create_app

    return _create_app(*args, **kwargs)
