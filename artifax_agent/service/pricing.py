"""Pricing table loader and fail-closed tier pricing checks (Layer 5, headless)."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Mapping

from ..schemas.budget import ModelPricingRate
from ..schemas.errors import ConfigError

__all__ = ["load_pricing", "tier_price_status"]


def load_pricing(path: str | Path | None) -> dict[str, ModelPricingRate]:
    """Load JSON pricing table from explicit path or ARTIFAX_PRICING_FILE."""
    src = str(path) if path is not None else os.environ.get("ARTIFAX_PRICING_FILE")
    if not src:
        return {}
    p = Path(src)
    if not p.is_file():
        raise ConfigError("PRICING_FILE_MISSING", str(p.name))
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        items = raw.items() if isinstance(raw, dict) else ((r["model_id"], r) for r in raw)
        return {
            mid: ModelPricingRate.model_validate({"model_id": mid, **{k: v for k, v in r.items() if k != "model_id"}})
            for mid, r in items
        }
    except (ValueError, KeyError, TypeError) as exc:
        raise ConfigError("PRICING_FILE_INVALID", str(exc)[:200]) from exc


def tier_price_status(
    pricing: Mapping[str, ModelPricingRate],
    *,
    reasoning_model: str | None,
    fast_model: str | None,
) -> dict[str, bool]:
    """Return whether each resolved tier model is present in the pricing table."""
    return {
        "reasoning": bool(reasoning_model and reasoning_model in pricing),
        "fast": bool(fast_model and fast_model in pricing),
    }
