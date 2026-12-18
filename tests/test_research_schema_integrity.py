"""Hermetic regressions for buffer, contract, literature and report schemas."""
from types import SimpleNamespace
from urllib.parse import unquote

import pytest

from hypo_verify.research.extractor import (
    QuantitativeInsightExtractor, classify_macro_scientific_domains,
    extract_parameters_from_text, normalize_to_si,
)
from hypo_verify.research.pipeline import HypothesisPipeline
from hypo_verify.research.report import build_research_report, extract_observables
from hypo_verify.research.search import LiteratureSearchClient, _channels_for_prompt
from hypo_verify.research.slot_schema import canonical_variable_map, validate_contract_slots, validate_slot_writes
from hypo_verify.schemas.research import ResearchBlueprint, SimulationResult, VerificationContract


def test_read_only_parameter_slots_cannot_be_written():
    with pytest.raises(ValueError, match='read-only parameter control'):
        validate_slot_writes('def simulation_step(buf, dt):\n    buf.data[4] = 1.0\n', {'control': 4}, {'control': 'read_only_parameter'})


def test_canonical_variable_map_is_collision_free_and_idempotent():
    contracts = [{'contract_id': 'c1', 'target_backend': 'cpp', 'initial_state': [0.0] * 9, 'invariants': [
        {'variable_name': name + '_positivity', 'assertion': f'state[{slot}] >= 0'}
        for name, slot in [('a', 2), ('b', 3), ('c', 4), ('d', 5), ('e', 6)]]}]
    validate_contract_slots(contracts)
    mapping = canonical_variable_map(contracts, {})
    assert {mapping[name] for name in ['a', 'b', 'c', 'd', 'e']} == {2, 3, 4, 5, 6}
    assert len(mapping) == len(set(mapping.values()))
    assert canonical_variable_map([], {'C_m': 0}) == {'C_m': 0}


@pytest.mark.parametrize('invariants', [
    [{'variable_name': 'pool_conservation', 'assertion': 'abs(state[4] + state[5] + state[4] - 3) < 1e-8'}],
    [{'variable_name': 'a_positivity', 'assertion': 'state[4] >= 0'}, {'variable_name': 'b_positivity', 'assertion': 'state[4] >= 0'}],
    [{'variable_name': 'peak_signal_finite', 'assertion': 'state[8] < 1e10'}, {'variable_name': 'peak_signal_bound', 'assertion': 'state[9] < 1'}],
])
def test_semantic_slot_errors_precede_smt(invariants):
    with pytest.raises(ValueError, match='SLOT_SCHEMA_ERROR'):
        validate_contract_slots([{'invariants': invariants}])






@pytest.mark.parametrize('unit,value,target,expected', [
    ('uF/cm^2', 1, 'F/m^2', 0.01), ('mF/cm^2', 1, 'F/m^2', 10),
    ('F/m^2', 1, 'F/m^2', 1), ('mS/cm^2', 1, 'S/m^2', 10),
    ('uS/cm^2', 1, 'S/m^2', 0.01), ('S/m^2', 0.0025, 'S/m^2', 0.0025),
    ('mV', 165, 'V', 0.165), ('uV', 1, 'V', 1e-6), ('nm', 7.5, 'm', 7.5e-9),
    ('um', 1, 'm', 1e-6), ('mM', 12, 'mol/m^3', 12), ('uM', 2, 'mol/m^3', 0.002),
    ('nM', 1, 'mol/m^3', 1e-6), ('K', 310.15, 'K', 310.15),
])
def test_compound_si_units(unit, value, target, expected):
    actual, actual_unit = normalize_to_si(value, unit)
    assert actual == pytest.approx(expected) and actual_unit == target


def test_full_unit_extraction_and_procedural_stopwords():
    params = extract_parameters_from_text('C_m = 1.0 uF/cm^2; simulate = 600 s; dual_k = 3; steps = 400; protocol = 2 s;', source='user_prompt')
    assert len(params) == 1 and params[0].name == 'c_m'
    assert params[0].si_value == pytest.approx(0.01) and params[0].si_unit == 'F/m^2'
    equations = QuantitativeInsightExtractor().equations_from_text('The law is J = -0.125 * k * x; n = 18; protocol = compute the next step.')
    assert any('0.125' in eq.rhs_python_hint for eq in equations)
    assert all(eq.lhs not in ('n', 'protocol') for eq in equations)


def test_biomedical_connectors_are_off_by_default(monkeypatch):
    monkeypatch.delenv('HYPO_ENABLE_BIOMED_CONNECTORS', raising=False)
    monkeypatch.delenv('INVAR_ENABLE_BIOMED_CONNECTORS', raising=False)
    channels = set(_channels_for_prompt('Cellular bioenergetics metabolism biochemistry electrochemistry membrane transport'))
    assert not channels & {'europe_pmc', 'pubmed', 'biorxiv', 'medrxiv'}


def test_domain_connectors_preserve_categories_and_log_timeouts(monkeypatch):
    monkeypatch.setenv('HYPO_ENABLE_BIOMED_CONNECTORS', '1')
    context = 'Cellular bioenergetics metabolism biochemistry electrochemistry membrane transport physiology'
    domains = classify_macro_scientific_domains(context)
    assert {'LIFE_SCIENCES_AND_BIOMEDICINE', 'CHEMICAL_AND_MATERIALS'} <= set(domains)
    assert {'europe_pmc', 'pubmed', 'biorxiv', 'medrxiv', 'pubchem'} <= set(_channels_for_prompt(context))
    urls = []
    def fetch(url, timeout):
        urls.append(unquote(url))
        if 'europepmc' in url:
            raise TimeoutError('mock connector timeout')
        if 'arxiv' in url:
            return '<feed xmlns="http://www.w3.org/2005/Atom"/>'
        return '{}'
    client = LiteratureSearchClient(fetch=fetch, offline=False)
    client.search('membrane bioenergetics chemical transport', prompt_or_query=context)
    for source in ['europe_pmc', 'biorxiv', 'medrxiv']:
        assert 'TimeoutError' in client.last_query_meta['by_source'][source]['error']
    assert all('cat:q-bio.*' in url and 'cat:physics.chem-ph' in url for url in urls if 'search_query=' in url)
    assert any('PUBLISHER:"biorxiv"' in url for url in urls)
    assert any('PUBLISHER:"medrxiv"' in url for url in urls)
    assert not client.last_query_meta['offline']


@pytest.mark.parametrize('invariants', [
    [{'variable_name': 'pool_conservation', 'assertion': 'state[ 1 ] + data[1] == 3.0'}],
    [{'variable_name': 'signal_bound', 'assertion': 'state[1]<1'}, {'variable_name': 'peak_signal_finite', 'assertion': 'math.isfinite(state[1])'}],
    [{'variable_name': 'signal_bound', 'assertion': 'state[-1]<1'}],
])
def test_alias_indices_and_extrema_collisions_are_rejected(invariants):
    with pytest.raises(ValueError, match='SLOT_SCHEMA_ERROR'):
        validate_contract_slots([{'invariants': invariants}])


@pytest.mark.asyncio
async def test_search_source_diagnostics_and_original_context_survive_sse(tmp_path):
    class Search:
        offline = False
        last_query_meta = {'by_source': {'europe_pmc': {'count': 0, 'error': 'TimeoutError'}},
                           'arxiv_categories': ['q-bio.*']}

        def search(self, query, limit, sources, context):
            assert 'membrane physiology electrochemistry' in context
            return []

    events = []

    async def callback(channel, data):
        events.append(data)

    machine = HypothesisPipeline(tmp_path, progress_cb=callback, search_client=Search())
    machine.blueprint = ResearchBlueprint(blueprint_id='probe', title='Probe', falsifiable_hypothesis='H',
        search_queries=[],
        research_prompt='membrane physiology electrochemistry', code_template='def simulation_step(buf, dt):\n    pass\n',
        contracts=[VerificationContract(contract_id='c', target_backend='cpp',
            invariants=[{'variable_name': 'x', 'assertion': 'state[0] >= 0'}])])
    assert await machine._literature_search(['generic model'], {}) == []
    done = next(event for event in events if event.get('event') == 'query_done')
    assert done['by_source']['europe_pmc']['error'] == 'TimeoutError'
    assert done['arxiv_categories'] == ['q-bio.*']


def test_report_only_verified_finite_mapped_observables():
    bp = ResearchBlueprint(blueprint_id='report', title='Observable filtering', falsifiable_hypothesis='Mapped quantities',
                           search_queries=[], code_template='def simulation_step(buf, dt):\n    pass\n',
                           contracts=[VerificationContract(contract_id='c', target_backend='cpp', invariants=[{'variable_name': 'x', 'assertion': 'state[0] >= 0'}])],
                           variable_map={'x': 0, 'x_bound': 0, 'psi_new': 1, 'pool': 2})
    result = SimulationResult(blueprint_id='report', contract_id='c', status='VERIFIED', execution_time_ms=1,
                              telemetry={'obs_x': 2.5, 'obs_x_bound': 3.0}, bundle_hash='hash')
    metrics = extract_observables(bp.variable_map, [result])
    assert list(metrics) == ['x']
    section = build_research_report(SimpleNamespace(blueprint=bp, results=[result], literature=[], status='VERIFIED', checkpoint_path=None)).split('## 2.')[0]
    assert '**2.5**' in section
    assert all(name not in section for name in ['x_bound', 'psi_new', '`pool`'])
    assert extract_observables(bp.variable_map, [result.model_copy(update={'status': 'FALSIFIED'})]) == {}
