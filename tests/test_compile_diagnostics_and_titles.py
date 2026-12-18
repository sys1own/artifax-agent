"""Compile-log visibility (one message per distinct code, no mid-word clipping) and plain-text literature titles."""
from __future__ import annotations

import json
from pathlib import Path

from hypo_verify.research.pipeline import _clip_error, _distinct_code_details
from hypo_verify.research.search import LiteratureResult, LiteratureSearchClient, clean_title


def test_compile_line_shows_a_message_for_each_distinct_code_not_just_the_first() -> None:
    diags = [
        {"code": "E_DANGLING_REFERENCE", "message": "Assumption 'asm_1' references unknown symbol 'xi_i'."},
        {"code": "E_DANGLING_REFERENCE", "message": "Assumption 'asm_2' references unknown symbol 'xi_i'."},
        {"code": "E_UNSUPPORTED_SYNTAX", "message": "eq_p_1: indexed sum is not supported."},
        {"code": "E_UNIT_INCOHERENT", "message": "eq_q: units differ."},
        {"code": "E_SCHEMA", "message": "a fourth code is capped"},
    ]
    text = _distinct_code_details(diags)
    assert text.count(" - ") == 3
    assert "E_DANGLING_REFERENCE: Assumption 'asm_1'" in text and "asm_2" not in text
    assert "E_UNSUPPORTED_SYNTAX: eq_p_1" in text and "E_SCHEMA" not in text
    assert _distinct_code_details([]) == ""


def test_terminal_error_is_clipped_on_a_word_boundary_never_mid_token() -> None:
    err = RuntimeError("FORMALIZATION_VALIDATION_FAILED attempt 3: " + "E_UNSUPPORTED_SYNTAX@equations:eq_p_1 " * 120)
    clipped = _clip_error(err, limit=300)
    assert clipped.endswith("…") and "E_UNSUPPORTED_SYNTAX@equations:eq_p_1" in clipped
    assert not clipped.removesuffix(" …").endswith(("@equat", "E_UNSUPPORTED_SYN"))




def test_literature_titles_are_plain_text() -> None:
    raw = "Average integrated coactivation of EMG <sub>RMS</sub> and <i>n</i> = 3 &amp; <scp>SNR</scp>"
    assert clean_title(raw) == "Average integrated coactivation of EMG RMS and n = 3 & SNR"
    assert clean_title("keeps a < b > c as written") == "keeps a < b > c as written"
    assert LiteratureResult("crossref", raw, "", "").title == clean_title(raw)


def test_every_connector_title_is_sanitised_at_parse_time() -> None:
    payload = json.dumps({"message": {"items": [{
        "title": ["Coactivation of EMG <sub>RMS</sub> (<i>n</i> = 3)"], "abstract": "<jats:p>physics</jats:p>",
        "container-title": ["Journal of Physics"], "URL": "https://x", "issued": {"date-parts": [[2020]]}, "type": "journal-article"}]}})
    (hit,) = LiteratureSearchClient._parse_crossref(payload)
    assert hit.title == "Coactivation of EMG RMS ( n = 3)".replace("( n", "(n")
