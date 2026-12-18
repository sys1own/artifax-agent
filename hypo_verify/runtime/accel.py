"""Runtime lossless-acceleration kill switch (`HYPO_ACCEL_CACHE=0`; legacy `INVAR_ACCEL_CACHE`)."""
from __future__ import annotations


from hypo_verify.config import env_get


def accel_enabled() -> bool:
    """Return True unless `HYPO_ACCEL_CACHE` is explicitly set to `'0'` (or false/off)."""
    raw = env_get("ACCEL_CACHE", "").strip().lower()
    return raw not in {"0", "false", "off", "no"}
