import pytest

from demos.evolution_benchmark import screen_control
from ybkit.evolution import Dataset, Proposal, enrich, observations


def test_screen_disambiguates_identical_tool_result():
    wide, narrow = screen_control()
    assert wide['exit_code'] == narrow['exit_code'] == 0
    assert wide['tool_only'] == narrow['tool_only'] == 'unknown'
    assert (wide['with_screen'], narrow['with_screen']) == ('pass', 'fail')


def test_observation_scope_and_provenance(tmp_path):
    from dataclasses import replace
    from demos.evolution import initial, observe, render, verify
    from ybkit.evolution import Evolution, SQLiteCheckpoints

    store = SQLiteCheckpoints(tmp_path / 'events.db')
    engine = Evolution(store, {'lines@1': render}, observe, {'visible@1': verify})
    engine.start(initial())
    h = engine.advance('report')
    tools = observations(h, 'tool', ['exit_code'])
    screen = observations(h, 'simulated_screen', ['visible'])
    p = Proposal('join', 'enrich@1', ['tools', 'screen'],
                 params={'key': 'step', 'fields': ['visible']})
    merged = enrich(p, [tools, screen])
    ref = merged.meta['skillplus.exchange@1'][0]['changes'][0]['sources'][0]
    assert ref['at'] == h.steps[0].observations[-1].at and ref['run_id'] == 'report'
    other = observations(replace(h, run_id='other'), 'simulated_screen', ['visible'])
    with pytest.raises(ValueError, match='run_id'):
        enrich(p, [tools, other])


def test_fill_gaps_and_preserve_nested_records():
    target = Dataset('local', [{'k': 1, 'a': None, 'b': False, 'c': 0}, {'k': 1}, {'k': '1'}],
                     {'vendor': 'kept'})
    peer = Dataset('peer', [{'k': 1, 'a': True, 'b': 0, 'c': False, 'd': [1], 'private': 2}])
    p = Proposal('collect', 'enrich@1', ['local', 'peer'],
                 params={'key': 'k', 'fields': ['a', 'b', 'c', 'd']})
    result = enrich(p, [target, peer])
    assert result.rows[0]['a'] is None and result.rows[0]['b'] is False
    assert type(result.rows[0]['c']) is int
    assert result.rows[1]['a'] is True and result.rows[1]['c'] is False
    assert result.rows[2] == {'k': '1'} and result.meta['vendor'] == 'kept'
    assert 'private' not in str(result) and 'd' not in target.rows[0]
    assert enrich(p, [result, peer]).rows == result.rows
    result.rows[0]['d'].append(2)
    assert result.rows[1]['d'] == peer.rows[0]['d'] == [1]
    assert result.meta['skillplus.exchange@1'][0]['changes'][0]['status'] == 'retained_conflict'


def test_source_disagreement_preserves_gap_and_agreement_tracks_both():
    a = Dataset('local', [{'k': 1}])
    b = Dataset('b', [{'k': 1, 'x': 0, 'y': 'yes'}])
    c = Dataset('c', [{'k': 1, 'x': False, 'y': 'yes'}])
    p = Proposal('merge', 'enrich@1', ['a', 'b', 'c'], params={'key': 'k', 'fields': ['x', 'y', 'z']})
    result = enrich(p, [a, b, c])
    assert result.rows == [{'k': 1, 'y': 'yes'}] == enrich(p, [a, c, b]).rows
    log = result.meta['skillplus.exchange@1'][0]['changes']
    assert [x['status'] for x in log] == ['conflict', 'filled', 'missing']
    assert [s['source'] for s in log[1]['sources']] == ['b', 'c']


@pytest.mark.parametrize('row', [{}, {'k': True}, {'k': None}, {'k': []}, 1])
def test_reject_invalid_keys(row):
    p = Proposal('x', 'enrich@1', ['a', 'b'], params={'key': 'k', 'fields': ['y']})
    with pytest.raises(ValueError, match='join key'):
        enrich(p, [Dataset('a', [row]), Dataset('b', [])])
