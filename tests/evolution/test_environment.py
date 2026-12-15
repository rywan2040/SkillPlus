from dataclasses import replace

import pytest

from demos.evolution import initial, plan
from demos.evolution_adaptation import adapt, engine, measurement, run
from ybkit.evolution import (Dataset, EvidenceExchange, SQLiteCheckpoints,
                             confirm_environment, suggest)


@pytest.fixture
def setup_runs(tmp_path):
    store = SQLiteCheckpoints(tmp_path / 'runs.db')
    wide = engine(store, 8, plan)
    wide.start(initial())
    prior = wide.advance('report', 3)
    target = replace(initial(), run_id='narrow', scope={'screen_width': 4})
    exchange = EvidenceExchange(tmp_path, target.run_id, target.criterion)
    return store, prior, target, exchange


def test_adapt_and_return(tmp_path):
    results = run(tmp_path)
    assert [(r['calls'], r['program']) for r in results] == [
        (3, 'lines@1'), (2, 'wrap@1'), (1, 'wrap@1'), (1, 'lines@1')]
    assert all(r['visible'] == ['build', 'test'] for r in results)


@pytest.mark.parametrize('probe', [None, measurement('narrow', 8), measurement('other', 4),
                                   replace(measurement('narrow', 4), source='untrusted'),
                                   Dataset('display_probe', [{'dimension': 'screen_width', 'value': v}
                                           for v in (4, 5)], {'run_id': 'narrow'})])
def test_delayed_probe_after_restart(tmp_path, setup_runs, probe):
    store, prior, target, exchange = setup_runs
    original = prior.dumps()
    assert suggest(prior, target, 'reuse', {'lines@1'}) is None
    narrow = engine(store, 4, lambda h: adapt(prior, h, exchange, probe))
    narrow.start(target)
    stalled = narrow.advance('narrow', 3)
    assert len(stalled.steps) == 1 and not stalled.pending and stalled.best is None
    issue, = exchange.requests().rows
    assert issue['value'] == 'screen_width' and issue['status'] == 'retained_conflict'
    restarted = engine(SQLiteCheckpoints(tmp_path / 'runs.db'), 4, plan)
    exchange = EvidenceExchange(tmp_path, 'narrow', target.criterion)
    history = restarted.load('narrow')
    proposals = adapt(prior, history, exchange, measurement('narrow', 4))
    assert not exchange.requests().rows and len(exchange.store.snapshot()) == 1
    restarted.extend(history, proposals)
    solved = restarted.advance('narrow')
    assert solved.best.proposal.parent == 'draft' and solved.best.proposal.params == {'width': 4}
    assert restarted.load('report').dumps() == original


@pytest.mark.parametrize('changes', [dict(goal='other'), dict(criterion='visible@2'),
                                     dict(scope={'screen_width': 4, 'schema': 'new'}),
                                     dict(scope={'screen_width': 8})])
def test_incompatible_or_unchanged(setup_runs, changes):
    _, prior, target, exchange = setup_runs
    assert confirm_environment(prior, replace(target, **changes), exchange, {'screen_width'},
                               measurement('narrow', 4), lambda *_: True) is None
    assert not exchange.store.snapshot()


def test_allowlist_and_typed_differences(setup_runs):
    _, prior, target, exchange = setup_runs
    prior = replace(prior, scope={'screen_width': 8, 'mode': False})
    target = replace(target, scope={'screen_width': 4, 'mode': 0})
    assert confirm_environment(prior, target, exchange, {'screen_width'}, None, lambda *_: True) is None
    assert not exchange.store.snapshot()
    probe = Dataset('probe', [{'dimension': k, 'value': v} for k, v in target.scope.items()],
                    {'run_id': 'narrow'})
    partial = replace(probe, rows=probe.rows[:1])
    assert confirm_environment(prior, target, exchange, set(target.scope), partial, lambda *_: True) is None
    assert [r['value'] for r in exchange.requests().rows] == ['mode']
    confirmed = confirm_environment(prior, target, exchange, set(target.scope), probe, lambda *_: True)
    assert len(confirmed.rows) == 2 and len(exchange.store.snapshot()) == 2


@pytest.mark.parametrize('screen,budget', [(False, 3), (True, 1)])
def test_missing_screen_or_budget(setup_runs, screen, budget):
    store, prior, target, exchange = setup_runs
    narrow = engine(store, 4, lambda h: adapt(prior, h, exchange, measurement('narrow', 4)), screen)
    narrow.start(replace(target, budget=budget))
    h = narrow.advance('narrow', 3)
    assert len(h.steps) == 1 and not h.pending and h.best is None
    assert h.steps[0].verdict.status == ('fail' if screen else 'unknown')


def test_new_display_failure_after_confirmation(setup_runs):
    store, prior, target, exchange = setup_runs
    narrow = engine(store, 4, lambda h: adapt(prior, h, exchange, measurement('narrow', 4)))
    narrow.start(target)
    assert narrow.advance('narrow').pending[0].program == 'wrap@1'
    assert not exchange.requests().rows
    changed = engine(store, 2, plan).advance('narrow')
    assert changed.best is None and changed.steps[-1].verdict.status == 'fail'
