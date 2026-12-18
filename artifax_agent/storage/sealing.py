"""BLAKE3 domain-separated commitments for artifax-agent artifacts.

Every commitment delegates to the frozen `_native` his.rs primitive: BLAKE3(tag_byte || RFC 8785 JCS(payload)).
Tags 0x10-0x17 are owned by artifax-agent and are disjoint from Falsum's 0x01-0x05 / 0x07 and the reserved range.
"""
from __future__ import annotations

import json
import math
from typing import Any

from hypo_verify import _native

TAG_TASK_SPEC_LOCK = 0x10
TAG_SYSTEM_MODEL_IR = 0x11
TAG_COMPONENT_INTERFACE = 0x12
TAG_COMPONENT_BODY = 0x13
TAG_CONSISTENCY_AUDIT = 0x14
TAG_REFUTATION_ENTRY = 0x15
TAG_RUN_CHECKPOINT = 0x16
TAG_INFEASIBILITY_CERT = 0x17
TAG_SHBT_KNOWLEDGE_PACK = 0x18

ARTIFAX_TAGS = frozenset(range(0x10, 0x19))
FALSUM_TAGS = frozenset({0x01, 0x02, 0x03, 0x04, 0x05, 0x07})


def _clean(obj: Any) -> Any:
    """JSON-safe projection: tuples -> lists, floats must be finite (non-finite values are refused, never hashed)."""
    if isinstance(obj, dict):
        return {str(k): _clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v) for v in obj]
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError("non-finite float cannot be sealed")
        return obj
    if hasattr(obj, "value") and not isinstance(obj, (str, int, float, bool)):  # Enum
        return _clean(obj.value)
    return obj


def canonical_json(obj: Any) -> str:
    """RFC 8785 JCS text of `obj` computed by the native canonicalizer."""
    return _native.py_jcs_canonicalize(json.dumps(_clean(obj), allow_nan=False))


def seal(tag: int, payload: Any) -> str:
    if tag not in ARTIFAX_TAGS:
        raise ValueError(f"tag 0x{tag:02x} is not an artifax-agent domain tag")
    return _native.py_domain_commit_json(tag, json.dumps(_clean(payload), allow_nan=False))


def seal_model(tag: int, model: Any, digest_field: str) -> str:
    """Seal a Pydantic model excluding its own digest field."""
    data = model.model_dump(mode="json", exclude={digest_field})
    return seal(tag, data)


def raw_digest(tag: int, data: bytes) -> str:
    if tag not in ARTIFAX_TAGS:
        raise ValueError(f"tag 0x{tag:02x} is not an artifax-agent domain tag")
    return _native.py_domain_commit_raw(tag, data)
