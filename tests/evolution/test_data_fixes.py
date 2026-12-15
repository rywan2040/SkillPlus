from copy import deepcopy

import pytest

from ybkit.evolution import (Dataset, EvidenceExchange, History, Observation, Proposal,
                             Step, Verdict, enrich, evaluate_quality, observations, recall)


def test_stale_observations_cannot_fill_gaps():
    data = Dataset('raw', [])
    steps = [Step(Proposal(key, 'p', [seed]), data, [Observation('sensor', x, {'x': x})],
                  Verdict('pass', 1, 'ok'), 0)
             for key, seed, x in [('bad', 'a', 3), ('good', 'b', 4)]]
    history = History('r', 'goal', {}, 'v', {'a': data, 'b': data}, [], 2, steps,
                      stale={'a': 'withdrawn', 'bad': 'withdrawn'})
    projected = observations(history, 'sensor', ['x'])
    assert projected.meta['observed_at'] == [4]
    target = Dataset('target', [{'step': 'bad'}, {'step': 'good'}], {'run_id': 'r'})
    join = Proposal('j', 'join', ['t', 's'], params={'key': 'step', 'fields': ['x']})
    assert enrich(join, [target, projected]).rows == [{'step': 'bad'}, {'step': 'good', 'x': 4}]
    assert history.steps[0].observations[0].facts == {'x': 3}


@pytest.mark.parametrize('indices', [(0, 0), (0,), (1, 0), ()])
def test_issue_list_must_match_original_snapshot(tmp_path, indices):
    ex = EvidenceExchange(tmp_path, 'r', 'v')
    p = Proposal('j', 'join', ['t', 's'], params={'key': 'id', 'fields': ['x', 'y']})
    base = ex(p, [Dataset('t', [{'id': 1}]), Dataset('s', [])])
    ids = base.meta['skillplus.issues@1']
    altered = deepcopy(base)
    altered.meta['skillplus.issues@1'] = [ids[i] for i in indices]
    proof = {ids[0]: Dataset('audit', [{'id': 1, 'x': 42}])}
    with pytest.raises(ValueError):
        ex.resolve(altered, proof if indices else {}, lambda *_: True)
    assert len(ex.requests().rows) == 2
    assert ex.resolve(base, proof, lambda *_: True).rows == [{'id': 1, 'x': 42}]
    assert len(ex.requests().rows) == 1


def test_recall_returns_independent_nested_scope():
    h = History('r', 'goal', {'env': {'size': [1]}}, 'v', {'a': Dataset('src', [])}, [], 1)
    recall(h, [h], query='env').rows[0]['value']['size'].append(2)
    assert h.scope == {'env': {'size': [1]}}


def test_large_integer_centroid_distances_are_exact():
    n = 2**53
    train = Dataset('train', [dict(id='a', group='g', x=n, label='z'),
                              dict(id='b', group='g', x=n+1, label='z'),
                              dict(id='c', group='g', x=n-2, label='zz')])
    holdout = Dataset('test', [dict(id='h', group='h', x=n-1, label='zz')])
    assert evaluate_quality(train, [], holdout).rows[0]['accuracy'] == 1


@pytest.mark.parametrize('left,right', [(1, True), (' ', ' ')])
def test_step_join_rejects_invalid_run_ids(left, right):
    p = Proposal('j', 'join', ['t', 's'], params={'key': 'step', 'fields': ['x']})
    target = Dataset('t', [{'step': 1}], {'run_id': left})
    source = Dataset('s', [{'step': 1, 'x': 42}], {'run_id': right})
    with pytest.raises(ValueError, match='run_id'):
        enrich(p, [target, source])
