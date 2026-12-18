"""Regression tests for literature query hygiene, readable search telemetry and Plan-mode error isolation.

Live failure that motivated them (resonant wireless-power-transfer prompt): the pre-seal literature query was the raw,
LaTeX-heavy prompt cut mid-token (``... $V_s = 10\\``), every retrieved paper was logged as a bare ``paper`` line, and
a Plan-mode provider failure surfaced as a log line while the hypothesis box was cleared.
"""
from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest

import hypo_verify
from hypo_verify.research.expert_prompt import generate_expert_research_prompt, looks_like_failure_text
from hypo_verify.research.search import (
    LiteratureResult,
    retrieve_before_sealing,
    sanitize_literature_query,
    strip_math_markup,
)

WPT_PROMPT = (
    r"Consider a resonant inductive wireless power transfer link operating at its exact resonant frequency with coil "
    r"resistances $R_1 = 1.0\ \Omega$, $R_2 = 1.0\ \Omega$, fixed RMS source voltage $V_s = 10\ \text{V}$, mutual "
    r"coupling reactance $X_M \in [2.0, 20.0]\ \Omega$, and positive resistive load $R_L > 0\ \Omega$. At resonance, load "
    r"power is $P_L = V_s^2 X_M^2 R_L / [R_1(R_2 + R_L) + X_M^2]^2$. Does there exist any pair $(X_M, R_L)$ that "
    r"simultaneously achieves $\eta \ge 0.80$ and $P_L \ge 0.80\,P_{L,\max}$?"
)
LATEX_RESIDUE = re.compile(r"[\\$^{}]|_\w")


# -- query sanitization ---------------------------------------------------------------------------------------------

def test_latex_heavy_prompt_yields_a_clean_word_boundary_query():
    query = sanitize_literature_query(WPT_PROMPT)
    assert query and not LATEX_RESIDUE.search(query), query
    assert len(query) <= 120 and len(query.split()) <= 12
    assert {"wireless", "power", "transfer"} <= set(query.lower().split())
    plain_words = set(re.findall(r"[A-Za-z]+", strip_math_markup(WPT_PROMPT)))
    assert all(word in plain_words for word in query.split()), "every query word must be a whole word of the prompt"


@pytest.mark.parametrize("cut", range(40, len(WPT_PROMPT), 23))
def test_truncating_the_prompt_anywhere_never_leaves_dangling_latex(cut):
    fragment = WPT_PROMPT[:cut]
    assert not LATEX_RESIDUE.search(sanitize_literature_query(fragment))
    # A dangling math opener that is never closed (e.g. "$V_s = 10\") must not survive either.
    assert "$" not in strip_math_markup(fragment) and "\\" not in strip_math_markup(fragment)


def test_clean_text_is_left_alone():
    assert strip_math_markup("damped pendulum energy loss") == "damped pendulum energy loss"
    assert sanitize_literature_query("damped pendulum energy loss") == "damped pendulum energy loss"
    assert sanitize_literature_query("") == ""


# -- pre-seal retrieval telemetry -------------------------------------------------------------------------------------

class _FakeClient:
    offline = False
    timeout = 2.0
    cache_dir = None

    def __init__(self):
        self.calls = []

    def search(self, query, max_results=None, sources=None, prompt_or_query=None):
        self.calls.append((query, prompt_or_query))
        return [LiteratureResult(source="arxiv", title=f"Resonant coupling study {i}", url=f"https://example.org/{i}",
                                 summary="s", year=2020 + i) for i in range(3)]






# -- Plan-mode failure isolation ----------------------------------------------------------------------------------------









def test_failure_text_detector_has_no_false_positives_on_physics():
    assert looks_like_failure_text("Request failed: x") and looks_like_failure_text("  Invalid timeout: y")
    assert not looks_like_failure_text("Does a request for energy fail when the timeout is invalid in a relay?")
    assert not looks_like_failure_text(WPT_PROMPT)


def test_generator_refuses_to_wrap_an_error_message_as_a_prompt():
    async def leaking(_prompt):
        return "expert prompt synthesis failed: upstream said no"

    with pytest.raises(RuntimeError, match="error message instead of a prompt"):
        asyncio.run(generate_expert_research_prompt("Verify energy conservation of a harmonic oscillator", leaking))




# -- claim ledger on LaTeX-typeset prompts ---------------------------------------------------------------------------------

def test_ledger_reads_latex_intervals_and_relations():
    from hypo_verify.research.claim_ledger import extract_claim_ledger

    ledger = extract_claim_ledger(WPT_PROMPT + r" Take $X_M \in [2.0, 20.0]\ \Omega$ and $R_L \in [0.1, 1000]\ \Omega$.")
    assert ledger.intervals["X_M"] == (2.0, 20.0) and ledger.intervals["R_L"] == (0.1, 1000.0)
    cmps = {(c.symbol_hint, c.comparator, c.threshold) for c in ledger.claim_clauses}
    assert ("eta", ">=", 0.8) in cmps and ("P_L", ">=", 0.8) in cmps


def test_domain_implied_clause_is_not_a_hypothesis_but_an_unguaranteed_one_is():
    from hypo_verify.research.claim_ledger import ClaimClause, clause_implied_by_domain, resolve_symbol

    box = {"R_L": [0.1, 1000.0]}
    mk = lambda sym, op, t: ClaimClause(raw_text="x", comparator=op, threshold=t, symbol_hint=sym, span=(0, 1))  # noqa: E731
    assert clause_implied_by_domain(mk("R_L", ">", 0.0), box)
    assert clause_implied_by_domain(mk("RL", ">=", 0.1), box)           # spelling-insensitive
    assert not clause_implied_by_domain(mk("R_L", ">", 1.0), box)       # a real, falsifiable claim
    assert not clause_implied_by_domain(mk("net_drive", ">", 0.0), box)  # unknown symbol is never implied
    assert resolve_symbol("X_{M}", ["XM", "R_L"]) == "XM"


def test_pinned_values_bind_to_differently_spelled_symbols():
    from hypo_verify.research.claim_ledger import extract_claim_ledger, user_locked_constants

    ledger = extract_claim_ledger(WPT_PROMPT)
    locked = user_locked_constants(ledger, ["R1", "R2", "Vs", "X_M"])
    assert locked["R1"] == 1.0 and locked["R2"] == 1.0, locked
    assert "X_M" not in locked


def test_every_query_done_event_names_its_query_even_on_deadline_or_error():
    class _Slow(_FakeClient):
        def search(self, *a, **k):
            raise RuntimeError("upstream down")

    events = []

    async def progress(channel, payload):
        events.append(payload)

    items, _digest, status = asyncio.run(retrieve_before_sealing(WPT_PROMPT, _Slow(), progress_cb=progress))
    assert items == [] and status == "ERROR"
    done = [e for e in events if e["event"] == "query_done"]
    assert done and all(e.get("query") and not LATEX_RESIDUE.search(e["query"]) for e in done)
