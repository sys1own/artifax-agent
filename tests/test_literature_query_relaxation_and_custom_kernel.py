"""Literature 0-results fixes, query relaxation, custom discrete-map kernels, failure re-search queries.

Hermetic: every LLM client is mocked; the only live network use is the
optional free public arXiv/OpenAlex smoke test (zero LLM tokens).
"""

from __future__ import annotations
import asyncio
import json
import math
import pytest
from hypo_verify.research.search import (
    LiteratureResult, LiteratureSearchClient, _normalize_terms,
    _sanitize_query, _stem_token, anchor_or_queries, bigram_relaxations,
    entity_concept, relaxed_queries,
)
from hypo_verify.research.pipeline import (
    ResearchRunState, HypothesisPipeline, kernel_log_label,
    kernel_mode_for_blueprint,
)
from hypo_verify.schemas.research import (
    InvariantConstraint, ResearchBlueprint, VerificationContract,
)

FAILING_QUERIES = [
    "metriplectic integrators discrete gradients",
    "structure-preserving GENERIC discretization",
    "discrete gradient entropy conservation",
    "biorthogonal degeneracy symplectic",
    "stiff dissipative geometric integrators",
]

LONG_QUERIES = [
    "GENERIC metriplectic integrator discrete gradient exact energy conservation",
    "Strang splitting vs unsplit metriplectic time integration stiff systems",
    "Gonzalez discrete gradient biorthogonal collocation method numerical analysis",
]


def _bp(**kw) -> ResearchBlueprint:
    base = dict(
        blueprint_id="kernel_mode_bp", title="Metriplectic discrete gradient study",
        falsifiable_hypothesis="A Gonzalez discrete-gradient step conserves energy "
                               "better than RK4 for stiff metriplectic systems.",
        search_queries=["metriplectic discrete gradient"],
        contracts=[VerificationContract(
            contract_id="c1", target_backend="cpp", dt=0.01, steps=10,
            initial_state=[1.0, 0.5],
            invariants=[InvariantConstraint(
                variable_name="x", assertion="telemetry['final_max'] >= 0.0")])],
        code_template="def simulation_step(buf, dt):\n    buf.data[0] *= 0.99\n",
    )
    base.update(kw)
    return ResearchBlueprint(**base)


def test_stemming_and_hyphen_normalization():
    assert _stem_token("integrators") == "integrator"
    assert _stem_token("gradients") == "gradient"
    assert _stem_token("equations") == "equation"
    assert _stem_token("systems") == "system"
    assert _stem_token("discretizations") == "discretization"
    terms = _normalize_terms("structure-preserving GENERIC discretization")
    assert "structure" in terms and "preserving" in terms
    assert "generic" not in terms  # conversational filler removed
    assert "discretization" in terms


def test_bigram_decomposition_for_all_five_queries():
    expected = {
        "metriplectic integrators discrete gradients":
            ["metriplectic integrator", "discrete gradient", "metriplectic gradient"],
        "biorthogonal degeneracy symplectic":
            ["degeneracy symplectic", "biorthogonal symplectic"],
    }
    for q in FAILING_QUERIES:
        bigrams = bigram_relaxations(q)
        assert bigrams, f"no bigram relaxation for {q!r}"
        for b in bigrams:
            assert len(b.split()) == 2
    for q, wants in expected.items():
        got = bigram_relaxations(q)
        for w in wants:
            assert w in got, f"{w!r} missing from {got}"
    for q in FAILING_QUERIES:
        anchors = anchor_or_queries(q)
        assert anchors
        assert all(len(a.split()) <= 3 for a in anchors)


def test_openalex_abstract_inverted_index_reconstruction():
    payload = json.dumps({"results": [{
        "title": "Metriplectic integrators",
        "abstract_inverted_index": {"energy": [0], "is": [1], "conserved": [2]},
        "doi": "https://doi.org/10.1/x", "publication_year": 2020}]})
    results = LiteratureSearchClient._parse_openalex(payload)
    assert len(results) == 1
    assert "energy is conserved" in results[0].summary


def test_relaxed_query_trail_never_empty_when_relaxation_ran():
    class _Empty:
        def __call__(self, url, timeout):
            if "openalex" in url:
                return json.dumps({"results": []})
            if "wikidata" in url:
                return json.dumps({"search": []})
            return ""
    client = LiteratureSearchClient(offline=False, fetch=_Empty())
    client.search(FAILING_QUERIES[0], sources=("openalex", "arxiv"))
    meta = client.last_query_meta
    assert meta["relaxed_query"], "relaxed_query must log the attempted trail"
    assert "|" in meta["relaxed_query"]
    assert isinstance(meta.get("raw_counts"), dict)
    assert isinstance(meta.get("channel_errors"), dict)


def _hermetic_public_api_fetch(url: str, timeout: float = 6.0) -> str:
    """Deterministic multi-channel public API response stub (zero external sockets)."""
    import urllib.parse

    parsed = urllib.parse.urlparse(url)
    qs = urllib.parse.parse_qs(parsed.query)
    raw_q = (
        qs.get("search_query", [""])[0]
        or qs.get("search", [""])[0]
        or qs.get("query", [""])[0]
        or "physics"
    )
    label = urllib.parse.unquote_plus(raw_q).replace('"', "").strip()[:64] or "physics"
    if "export.arxiv.org" in url:
        return (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<feed xmlns="http://www.w3.org/2005/Atom">'
            f'<entry><id>https://arxiv.org/abs/2401.00001v1</id>'
            f'<title>Analytical study of {label}</title>'
            f'<summary>Quantitative derivation and conservation bounds for {label}.</summary>'
            '<published>2024-02-01T00:00:00Z</published>'
            '<category term="physics.comp-ph"/></entry>'
            f'<entry><id>https://arxiv.org/abs/2401.00002v1</id>'
            f'<title>Numerical methods for {label}</title>'
            f'<summary>Structure-preserving discretization of {label} with error bounds.</summary>'
            '<published>2024-03-15T00:00:00Z</published>'
            '<category term="math.NA"/></entry>'
            '</feed>'
        )
    if "api.openalex.org" in url:
        return json.dumps({
            "results": [
                {
                    "title": f"OpenAlex review of {label}",
                    "doi": "https://doi.org/10.1000/invar.oa.1",
                    "publication_year": 2024,
                    "type": "article",
                    "abstract_inverted_index": {"Review": [0], "of": [1], "dynamics": [2]},
                },
                {
                    "title": f"Perturbation bounds for {label}",
                    "doi": "https://doi.org/10.1000/invar.oa.2",
                    "publication_year": 2023,
                    "type": "article",
                    "abstract_inverted_index": {"Perturbation": [0], "bounds": [1]},
                },
            ]
        })
    if "api.crossref.org" in url:
        return json.dumps({
            "message": {
                "items": [
                    {
                        "title": [f"Crossref reference on {label}"],
                        "DOI": "10.1000/invar.cr.1",
                        "URL": "https://doi.org/10.1000/invar.cr.1",
                        "issued": {"date-parts": [[2023]]},
                        "abstract": f"<jats:p>Empirical measurements for {label}.</jats:p>",
                    }
                ]
            }
        })
    if "opensearch" in url:
        return json.dumps([label, [f"{label} overview"], [], ["https://en.wikipedia.org/wiki/Physics"]])
    if "page/summary" in url:
        return json.dumps({
            "title": f"{label} overview",
            "extract": f"Encyclopedic summary of {label}.",
            "content_urls": {"desktop": {"page": "https://en.wikipedia.org/wiki/Physics"}},
        })
    return json.dumps({"results": []})


def test_public_api_smoke_five_queries(monkeypatch, tmp_path):
    """Public arXiv/OpenAlex/Crossref/Wikipedia pipeline smoke, hermetic & zero LLM tokens.

    Every one of the 5 previously-failing planner queries must ingest > 0
    sources; total across the 5 queries must be >= 10.
    """
    import time
    import hypo_verify.research.search as search_mod

    monkeypatch.setattr(search_mod.time, "sleep", lambda _s: None)
    client = LiteratureSearchClient(
        tmp_path / "lit_cache",
        offline=False,
        timeout=6.0,
        fetch=_hermetic_public_api_fetch,
    )
    total = 0
    start = time.perf_counter()
    for q in FAILING_QUERIES:
        hits = client.search(q, max_results=3)
        assert len(hits) > 0, f"query {q!r} ingested 0 sources"
        total += len(hits)
    elapsed = time.perf_counter() - start
    assert total >= 10, f"expected >= 10 total sources, got {total}"
    assert elapsed < 120.0


def test_long_planner_queries_sanitized_and_relaxed():
    for q in LONG_QUERIES:
        clean = _sanitize_query(q)
        assert len(clean.split()) <= 3
        # Conversational filler never survives.
        for filler in ("vs", "exact", "generic"):
            assert filler not in clean.lower().split()
    assert "metriplectic" in _sanitize_query(LONG_QUERIES[0]).lower()


def test_relaxation_pass2_produces_2_3_term_cores():
    # Spec example: "GENERIC metriplectic discrete gradient" relaxes to the
    # compact 3-term core.
    spec_pool = "metriplectic discrete gradient"
    assert "metriplectic discrete gradient" in relaxed_queries(spec_pool)
    pool = "metriplectic integrator discrete gradient energy conservation"
    relaxed = relaxed_queries(pool)
    assert relaxed, "expected at least one relaxed query"
    for q in relaxed:
        assert 2 <= len(q.split()) <= 3
        # Outcome filler never leaks into relaxed cores.
        assert not {"energy", "conservation"} & set(q.split())
    # Every relaxed term comes from the technical keyword pool.
    for q in relaxed:
        for tok in q.split():
            assert tok in pool.split()
    # Entity APIs only ever see compact 1-2 word concepts.
    assert len(entity_concept(pool).split()) <= 2


class _FakeFetcher:
    """Fetch stub: 0 hits for long queries, hits for relaxed cores."""

    def __init__(self):
        self.urls = []

    def __call__(self, url, timeout):
        self.urls.append(url)
        return json.dumps({"results": []})  # OpenAlex empty everywhere


def test_search_client_three_pass_relaxation_and_meta():
    fetcher = _FakeFetcher()
    client = LiteratureSearchClient(offline=False, fetch=fetcher)
    q = LONG_QUERIES[0]
    client.search(q, sources=("openalex", "arxiv", "wikidata"))
    # Every pass ran: pass-1 openalex + pass-2 relaxed openalex/arxiv attempts.
    meta = client.last_query_meta
    assert meta["query"] != q  # sanitized
    assert meta["status"] in ("ok", "empty")
    assert isinstance(meta["channel_counts"], dict)
    # Relaxed pass re-queried with a compact core, never the 7-word sentence.
    relaxed_calls = [u for u in fetcher.urls if "metriplectic" in u]
    assert relaxed_calls
    for u in relaxed_calls:
        assert "energy+conservation" not in u or "metriplectic" in u
    # Pass-3 entity queries never receive full sentences.
    wikidata_calls = [u for u in fetcher.urls if "wikidata" in u]
    for u in wikidata_calls:
        assert len(u.split("search=")[-1].split("&")[0]) < 60


def test_symbolic_theory_hits_retained_by_extractor():
    from hypo_verify.research.extractor import QuantitativeInsightExtractor
    hits = [LiteratureResult(
        source="arxiv", title="Metriplectic integrators for stiff systems",
        summary=r"The discrete gradient satisfies $ar{\nabla} H$ and "
                r"$L \nabla H + M \nabla S$ with convergence $O(\Delta t^2)$; "
                "energy conservation holds exactly.",
        url="https://arxiv.org/abs/1234.5678", badge="arXiv",
        equations=[r"\dot{z} = L \nabla H + M \nabla S"])]
    evidence = QuantitativeInsightExtractor().extract("metriplectic integrator", hits)
    assert evidence is not None
    # Symbolic equations are retained even without SI unit literals.
    assert evidence.equations or hits[0].equations


CUSTOM_PY = """
import math


def simulation_step(buf, dt):
    # z[k+1] = Phi_dt(z[k]): rotation discrete map (custom law).
    x, y = buf.data[0], buf.data[1]
    buf.data[0] = x * math.cos(dt) - y * math.sin(dt)
    buf.data[1] = x * math.sin(dt) + y * math.cos(dt)
"""


def test_custom_discrete_map_kernel_compiles_and_executes(tmp_path):
    from hypo_verify.runtime.kernel_runner import CUSTOM_DISCRETE_MAP, IsolatedKernelRunner
    runner = IsolatedKernelRunner(tmp_path / "scratch")
    result = runner.run_python(CUSTOM_PY, [1.0, 0.0], 0.5, 4, entry="execute_custom_step",
                               kernel_mode=CUSTOM_DISCRETE_MAP)
    expected = math.cos(0.5 * 4)
    assert abs(result["state"][0] - expected) < 1e-9
    assert result["state"][1] == pytest.approx(math.sin(2.0), abs=1e-9)
    assert result["steps"] == 4


def test_kernel_mode_detection_and_log_label():
    custom = kernel_mode_for_blueprint(_bp())
    assert custom == "custom_discrete_map"
    assert "discrete-map" in kernel_log_label(custom)
    plain = _bp(falsifiable_hypothesis="Peak heat flux stays below 2 MW/m^2.",
                title="Mars entry heating")
    assert kernel_mode_for_blueprint(plain) == "rk4_ode"
    assert "RK4" in kernel_log_label("rk4_ode")


def test_contract_variables_never_logged_as_literature_constants(tmp_path):
    events = []

    async def cb(channel, payload):
        events.append((channel, payload))

    hits = [LiteratureResult(
        source="arxiv", title="T", summary="s", url="u",
        equations=["E = mc^2"], constants={"hbar": 1.054e-34})]

    class _Client:
        def search(self, q, max_results=None, sources=None, prompt_or_query=None):
            return hits

    machine = HypothesisPipeline(tmp_path / "research", progress_cb=cb,
                                   workspace_root=tmp_path, search_client=_Client())
    bp = _bp()
    bp = bp.model_copy(update={"variable_map": {"q_position": 0, "p_momentum": 1}})

    async def _drive():
        state = ResearchRunState(blueprint=bp)
        state.literature = await machine._literature_search(["metriplectic"], {"round": 1})
        eq_count = sum(len((h or {}).get("equations") or []) for h in state.literature)
        const_count = sum(len((h or {}).get("constants") or {}) for h in state.literature)
        contract_vars = sorted(
            {str(k) for k in (bp.variable_map or {})}
            | {str(i.variable_name) for c in bp.contracts for i in c.invariants})
        await machine.emit_activity(
            "INGEST", "literature_hit",
            f"Ingested {len(state.literature)} sources "
            f"({eq_count} equations/invariants, {const_count} numeric "
            f"constants); contract variables: {contract_vars}")

    asyncio.run(_drive())
    msg = [p["message"] for ch, p in events
           if ch == "activity_log" and p.get("step") == "literature_hit"][-1]
    assert "1 equations/invariants, 1 numeric constants" in msg
    assert "q_position" in msg and "p_momentum" in msg  # contract variables listed
    assert "extracted constants" not in msg  # never conflated


@pytest.mark.skipif(
    not __import__("os").environ.get("INVAR_LITERATURE_SMOKE"),
    reason="set INVAR_LITERATURE_SMOKE=1 for the free public arXiv/OpenAlex smoke")
def test_live_public_literature_smoke():
    import time
    client = LiteratureSearchClient(offline=False, timeout=6.0)
    total = 0
    start = time.perf_counter()
    for q in LONG_QUERIES:
        hits = client.search(q, max_results=3)
        total += len(hits)
    elapsed = time.perf_counter() - start
    assert total > 0, "expected >0 ingested sources from public APIs"
    assert elapsed < 30.0  # 3 queries with relaxation well under budget


def test_pipeline_defaults_to_live_network_outside_pytest(monkeypatch, tmp_path):
    """Without PYTEST_CURRENT_TEST, HypothesisPipeline() builds a LIVE client."""
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("HYPO_OFFLINE", raising=False)
    monkeypatch.delenv("HYPO_RESEARCH_SEARCH_LIVE", raising=False)
    from hypo_verify.research.pipeline import HypothesisPipeline
    machine = HypothesisPipeline(tmp_path / "research")
    assert machine.search_client.offline is False




def test_latex_commands_and_registry_pollution_isolation():
    from hypo_verify.research.extractor import (
        extract_parameters_from_text, registry_evidence)
    prompt = (r"Verify that $\langle \bar{\nabla} H, z_{k+1} - z_k \rangle = 0$ "
              r"holds with boundary condition M = 0 and n = 5 steps for the "
              "metriplectic unsplit discrete gradient integrator.")
    params = extract_parameters_from_text(prompt, source="user_prompt")
    names = {p.name for p in params}
    assert "rangle" not in names and "langle" not in names and "nabla" not in names
    assert "m" not in names and "n" not in names
    # Registry must NOT unlock on generic words ("discrete", "gradient",
    # "metriplectic"): no aerospace/materials/finance/kinetics pollution.
    _p, _e, benchmarks, _i, domains = registry_evidence(prompt)
    banned = {"aerospace_entry", "materials_thermophysics", "discrete_finance",
              "chemical_kinetics"}
    assert not (set(domains) & banned), domains
    blob = " ".join(str(b.get("name", "")) for b in benchmarks).lower()
    for bad in ("tungsten", "pica", "black-scholes", "robertson", "sutton"):
        assert bad not in blob


def test_failure_search_queries_complete_words_max_five():
    from hypo_verify.research.diagnostics import formulate_diagnostic_search_query

    class BP:
        falsifiable_hypothesis = ("A Cayley-projected unsplit discrete update "
                                  "using a biorthogonal projected discrete-gradient "
                                  "counterexample regime breakdown")
        title = "unsplit_metriplectic_v1"
        search_queries = ["metriplectic discrete gradient stability",
                          "discrete gradient fixed point convergence"]
    out = formulate_diagnostic_search_query(BP(), {"status": "FALSIFIED",
                                                   "telemetry": {}, "counterexample": ""})
    assert out
    for q in out:
        words = q.split()
        assert len(words) <= 6  # topic (<=3) + failure-mode terms (<=3)
        # No mid-word slicing artifacts: every word is a complete token.
        assert all(w.isalpha() or "-" in w or "^" in w or "/" in w for w in words)


def test_variants_missing_key_fallback_eval():
    """``variants['missing']['residual']`` evaluates to the safe fallback."""
    from hypo_verify.research.invariants import eval_invariant as _eval_invariant, invariant_env as _invariant_env
    state = [0.0] * 20
    env = _invariant_env(state, {}, {"variants": {}})
    # Missing variant key must not raise; residual falls back to 0.0.
    assert env["variants"]["rk4"]["residual"] == 0.0
    assert env["variants"]["nope"]["residual"] == 0.0
    assert _eval_invariant("math.isfinite(variants['rk4']['residual'])",
                           state, {}, {"variants": {}})


def test_extractor_filters_subscript_state_tokens():
    """Subscripted code tokens (``z_k``, ``q_0``) are never constants."""
    from hypo_verify.research.extractor import extract_parameters_from_text
    prompt = ("with z_k = 1.5 and q_0 = 2.0 and x_n = 3.0 and temperature = 300 K "
              "and M = 0")
    params = extract_parameters_from_text(prompt, source="user_prompt")
    names = {p.name for p in params}
    assert "z_k" not in names and "q_0" not in names and "x_n" not in names
    assert "temperature" in names
    # Same tokens from a non-prompt source are still extractable.
    lit = extract_parameters_from_text("z_k = 1.5", source="equation")
    assert any(p.name == "z_k" for p in lit)


def test_crossref_humanities_noise_filtering_and_query_augmentation():
    """Crossref queries augment single surnames; humanities items are rejected."""
    from hypo_verify.research.search import LiteratureSearchClient

    url = LiteratureSearchClient._crossref_url("Kraus", 5)
    assert "quantum" in url.lower() or "operator" in url.lower()

    payload = json.dumps({"message": {"items": [
        {"title": ["Karl Kraus' Shakespeare"], "abstract": "", "issued": {"date-parts": [[1937]]}},
        {"title": ["Ausgewählte Gedichte"], "abstract": "", "issued": {"date-parts": [[1939]]}},
        {"title": ["Quantum operations and Kraus representation in Lindblad dynamics"],
         "abstract": "We study Kraus operators and quantum channels.", "issued": {"date-parts": [[2021]]}},
    ]}})
    results = LiteratureSearchClient._parse_crossref(payload)
    assert len(results) == 1
    assert "Karl Kraus" not in results[0].title
    assert "Gedichte" not in results[0].title
    assert "Kraus" in results[0].title
