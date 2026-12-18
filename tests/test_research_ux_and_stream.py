"""Research UX hardening: offline UI contract, SSE heartbeats, vault auto-recovery and literature
query normalization.

Fully hermetic: offline search clients and DOM/source inspection. ZERO live API tokens.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Dict, List

import pytest

from hypo_verify.research.search import LiteratureSearchClient, _sanitize_query
from hypo_verify.research.vault import ResearchVaultManager

INDEX_HTML = (Path(__file__).resolve().parents[1]
              / "hypo_verify" / "static" / "index.html")

def _function_source(text: str, name: str, end_marker: str) -> str:
    start = text.index(f"function {name}(")
    end = text.index(end_marker, start)
    return text[start:end]


# -- Test 1: offline single-page UI contract -----------------------------------



# -- Test 2: SSE keep-alive heartbeat ---------------------------------------------



# -- Test 3: vault auto-recovery via the HTTP API --------------------------------



# -- Test 4: literature query normalizer -----------------------------------------

def test_query_normalizer_reduces_sentences_to_technical_terms():
    out = _sanitize_query(
        "Sutton-Graves stagnation heating coefficient Mars CO2 N2 SI units")
    words = out.split()
    assert len(words) <= 5, f"too many words: {out!r}"
    assert "Sutton-Graves" in words
    assert "Mars" in words

    # Filler phrases and punctuation are stripped; decimals survive.
    out2 = _sanitize_query(
        "Simulate Martian aeroshell aerothermodynamics at 5.8 km/s "
        "(entry interface conditions) using Mars-GRAM 2010 SI units")
    assert "5.8" in out2.split()
    assert "SI" not in out2.split() and "units" not in out2.split()
    assert len(out2.split()) <= 5

    # Short technical queries pass through untouched.
    assert _sanitize_query("KdV soliton") == "KdV soliton"

    # Zero-result fallback: aerospace domain constants keep the kernel fed.
    client = LiteratureSearchClient(offline=True)
    hits = client.search("Sutton-Graves stagnation heating Mars CO2 N2")
    assert hits and hits[0].source == "fallback_constants"
    assert "sutton_graves_stagnation_coeff" in hits[0].summary
    # Non-domain queries still degrade to empty (no fabricated constants).
    assert client.search("offline query with no domain") == []
