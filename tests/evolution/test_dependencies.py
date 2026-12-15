from dataclasses import replace

import pytest

from ybkit.evolution import (Dataset, Evolution, History, Observation, Proposal,
                             SQLiteCheckpoints, Verdict, suggest)


def evidence(status='pass'):
    return [Observation('audit', 1, {'status': status})]


def graph(tmp_path):
    e = Evolution(SQLiteCheckpoints(tmp_path / 'graph.db'), {'p': lambda p, ds: ds[0]},
                  lambda *args: evidence(), {'v': lambda h, p, d, obs:
                  Verdict(obs[0].facts['status'], 1, 'checked')})
    h = History('r', 'g', {}, 'v', {'a': Dataset('a', [1]), 'b': Dataset('b', [2])},
                [Proposal('x', 'p', ['a'])], 4)
    assert '"stale"' not in h.dumps()
    e.start(h)
    h = e.extend(e.advance('r'), [Proposal('y', 'p', ['x', 'b'])])
    h = e.extend(e.advance('r'), [Proposal('z', 'p', ['y']),
                                  Proposal('branch', 'p', ['b'], 'branch', 'x')])
    return e, h


def test_selective_invalidation_and_restart(tmp_path):
    e, h = graph(tmp_path)
    assert h.affected('a') == ['a', 'x', 'y', 'z']
    h = e.invalidate(h, 'a', 'source withdrawn')
    assert h.best is None and h.steps[0].verdict.status == 'pass'
    assert e.load('r') == h and h.current()[1].verdict.status == 'unknown'
    h = e.advance('r', 10)
    assert h.best.proposal.id == 'branch' and [p.id for p in h.pending] == ['z']
    with pytest.raises(ValueError, match='changed seed'):
        e.confirm_seed(h, 'a', Dataset('a', [True]))
    h = e.confirm_seed(h, 'a', Dataset('a', [1]))
    with pytest.raises(ValueError, match='stale inputs'):
        e.review(h, 'y', evidence())
    h = e.review(h, 'x', evidence('fail'))
    assert set(h.stale) == {'x', 'y'}
    h = e.review(h, 'x', evidence())
    assert list(h.stale) == ['y'] and e.advance('r') == h
    e.review(h, 'y', evidence())
    assert e.advance('r').steps[-1].proposal.id == 'z'


def test_merging_roots_and_snapshot_validation(tmp_path):
    e, h = graph(tmp_path)
    with pytest.raises(ValueError, match='incomplete'):
        replace(h, stale={'x': 'withdrawn'})
    with pytest.raises(KeyError):
        e.invalidate(h, 'z', 'pending')
    h = e.invalidate(e.invalidate(h, 'x', 'withdrawn'), 'b', 'missing')
    h = e.review(h, 'x', evidence())
    with pytest.raises(ValueError, match='stale inputs'):
        e.review(h, 'y', evidence())
    assert e.advance('r') == h
    with pytest.raises(ValueError, match='stale active'):
        replace(h, active='z')


def test_reuse_requires_current_source_and_target(tmp_path):
    e, h = graph(tmp_path)
    target = History('other', 'g', {}, 'v', {'a': h.seeds['a']}, [], 1)
    assert suggest(h, target, 'reuse', {'p'})
    assert suggest(h, replace(target, stale={'a': 'withdrawn'}), 'reuse', {'p'}) is None
    assert suggest(e.invalidate(h, 'x', 'withdrawn'), target, 'reuse', {'p'}) is None
