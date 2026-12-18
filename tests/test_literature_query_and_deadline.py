"""Prompt-2 regression: a concise literature query and pre-seal retrieval that keeps partial hits.

Live failure: the pre-seal query was an 11-word narrative string (``... carries constant current ...``) and the whole
multi-pass search ran under a single ``wait_for``; a slow connector (or a slow relaxed pass) therefore made the run
log ``0 sources retrieved [DEADLINE]`` even though faster connectors had already returned hits. Everything here is
offline: connectors are replaced by an injected ``fetch`` function.
"""
from __future__ import annotations

import asyncio
import threading
import time

import pytest

from hypo_verify.research.search import (
    LiteratureSearchClient,
    retrieve_before_sealing,
    sanitize_literature_query,
)

PROMPT_2 = (
    r"A spacecraft power semiconductor die at temperature $T$ (in K) carries constant current "
    r"$I \in [8.0, 22.0]\ \text{A}$ with temperature-dependent Joule heating "
    r"$P_{\text{in}}(T) = I^2 R_0 \exp(\gamma (T - T_a))$, where $R_0 = 0.05\ \Omega$, "
    r"$\gamma = 0.012\ \text{K}^{-1}$, and ambient sink temperature $T_a = 300\ \text{K}$. It rejects heat via both "
    r"conduction and thermal radiation: $P_{\text{out}}(T) = (T - T_a)/R_{\text{th}} + \epsilon \sigma A (T^4 - T_a^4)$, "
    r"with $R_{\text{th}} = 6.0\ \text{K/W}$, emissivity $\epsilon = 0.85$, radiating area $A = 0.02\ \text{m}^2$. "
    r"Locate the exact critical current boundary $I_{\text{crit}} \in [8.0, 22.0]\ \text{A}$ separating the regime that "
    r"admits a locally stable thermal equilibrium ($P_{\text{in}}(T) = P_{\text{out}}(T)$ with "
    r"$d(P_{\text{out}} - P_{\text{in}})/dT > 0$ and $T \in [300, 550]\ \text{K}$) from thermal runaway."
)
NARRATIVE = {"carries", "carry", "operates", "admits", "separating", "rejects", "locate", "exact", "regime", "locally"}
DOMAIN_TERMS = {"spacecraft", "semiconductor", "thermal", "runaway", "joule", "heating", "radiation", "conduction",
                "temperature", "equilibrium"}


def test_prompt_2_distills_to_a_compact_technical_query():
    query = sanitize_literature_query(PROMPT_2)
    words = query.lower().split()
    assert 3 <= len(words) <= 7, query
    assert not NARRATIVE & set(words), query
    assert len(DOMAIN_TERMS & set(words)) >= 4, query
    assert {"thermal", "runaway"} <= set(words), query
    assert len(words) == len(set(words)), "no repeated terms"


def test_compound_qualifiers_collapse_onto_their_head_noun():
    words = sanitize_literature_query("A die with temperature-dependent heating and temperature sensing").lower().split()
    assert "temperature-dependent" not in words and words.count("temperature") == 1


# -- connectors behind an injected fetch ---------------------------------------------------------------------------

ATOM = """<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">{entries}</feed>"""
ENTRY = ("<entry><id>http://arxiv.org/abs/2001.0000{i}</id><title>Thermal runaway in power semiconductors {i}</title>"
         "<summary>Joule heating and radiative cooling.</summary><published>2020-01-01T00:00:00Z</published></entry>")


class _Net:
    """Fake network: arXiv answers instantly (only to short AND queries when ``strict``), everything else hangs."""

    def __init__(self, *, strict: bool = False) -> None:
        self.strict = strict
        self.release = threading.Event()
        self.urls: list[str] = []

    def __call__(self, url: str, timeout: float) -> str:
        self.urls.append(url)
        if "export.arxiv.org" in url:
            import urllib.parse
            decoded = urllib.parse.unquote(url)
            if self.strict and " OR " in decoded:
                return ATOM.format(entries="")
            return ATOM.format(entries="".join(ENTRY.format(i=i) for i in range(3)))
        if "ar5iv" in url:
            return "<html></html>"
        self.release.wait(15)  # a connector that never answers inside the budget
        raise OSError("released")


@pytest.fixture()
def net():
    n = _Net()
    yield n
    n.release.set()


def test_client_returns_fast_connector_hits_when_a_slow_connector_overruns_the_deadline(net):
    client = LiteratureSearchClient(offline=False, timeout=8.0, fetch=net)
    sink: list = []
    started = time.monotonic()
    hits = client.search("thermal runaway power semiconductor", 5, None, PROMPT_2, deadline_s=1.5, partial_sink=sink)
    assert time.monotonic() - started < 4.0, "search must give up on the slow connector instead of waiting for it"
    assert hits and all(h.source == "arxiv" for h in hits)
    assert sink and {h.title for h in hits} <= {h.title for h in sink}
    meta = client.last_query_meta
    assert meta["deadline_hit"] is True
    assert "Deadline" in " ".join(meta["channel_errors"].values())


def test_pre_seal_retrieval_keeps_partial_hits_instead_of_reporting_deadline(net):
    events: list[dict] = []

    async def progress(channel, payload):
        events.append(payload)

    client = LiteratureSearchClient(offline=False, timeout=8.0, fetch=net)
    started = time.monotonic()
    items, _digest, status = asyncio.run(retrieve_before_sealing(PROMPT_2, client, deadline_s=1.5, progress_cb=progress))
    assert time.monotonic() - started < 4.0
    assert status == "OK" and len(items) >= 1, (status, items)
    assert {i["source"] for i in items} == {"arxiv"}
    done = [e for e in events if e["event"] == "query_done"][-1]
    assert done["count"] == len(items) and done.get("partial") is True and done["status"] == "OK"
    assert any("export.arxiv.org" in u for u in net.urls), "the injected fetch (not the real network) must be used"


def test_a_slow_empty_primary_pass_does_not_starve_the_relaxed_queries():
    net = _Net(strict=True)  # the primary (OR-of-bigrams) arXiv query is empty; only the relaxed 2-term AND query hits
    try:
        client = LiteratureSearchClient(offline=False, timeout=8.0, fetch=net)
        started = time.monotonic()
        items, _digest, status = asyncio.run(retrieve_before_sealing(PROMPT_2, client, deadline_s=3.0))
        elapsed = time.monotonic() - started
        assert status == "OK" and items, (status, elapsed)
        assert elapsed < 6.0
    finally:
        net.release.set()


def test_a_total_blackout_still_reports_deadline_honestly():
    net = _Net()
    try:
        # every connector hangs: nothing to keep, so the honest status is DEADLINE (never a fabricated hit)
        net2 = lambda url, timeout: net.release.wait(15) and (_ for _ in ()).throw(OSError("x"))  # noqa: E731
        client = LiteratureSearchClient(offline=False, timeout=8.0, fetch=net2)
        items, _digest, status = asyncio.run(retrieve_before_sealing(PROMPT_2, client, deadline_s=0.8))
        assert items == [] and status in {"DEADLINE", "EMPTY"}
    finally:
        net.release.set()
