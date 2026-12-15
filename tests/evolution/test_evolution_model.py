from dataclasses import replace

import pytest

from ybkit.evolution.model import Dataset, History, Observation, Proposal, Step, Verdict


def test_history_round_trip_and_branch_merge():
    raw = Dataset('原始', [None, 0, False, 'a\u2028b', 0], {'foreign': {'extra': [1]}})
    a = Proposal('a', 'p@1', ['raw'])
    b = Proposal('b', 'q@2', ['raw'], 'branch', 'a')
    c = Proposal('c', 'p@1', ['a', 'b'], 'deepen', 'a', {'n': 2})
    step = Step(a, raw, [Observation('ui', 2, {'ok': True})], Verdict('pass', .7, 'ok'), 1)
    alt = replace(step, proposal=b, verdict=Verdict('fail', 1, 'stale'))
    h = History('run', 'goal', {}, 'criterion@1', {'raw': raw}, [c], 3, [step, alt])
    assert History.loads(h.dumps()) == h
    assert h.best == step
    assert h.datasets()['b'] == raw
    for invalid in (replace(c, id='b'), replace(c, inputs=['b']), replace(c, program='q'),
                    replace(c, inputs=['c']), replace(c, parent='missing')):
        with pytest.raises(ValueError):
            replace(h, pending=[invalid])
    with pytest.raises(ValueError, match='evidence'):
        replace(step, observations=[])
    with pytest.raises(ValueError, match='version'):
        History.loads(h.dumps().replace('"version":1', '"version":2'))


@pytest.mark.parametrize('bad', [float('nan'), (1, 2), {2: 'lost'}, object()])
def test_reject_lossy_dataset(bad):
    with pytest.raises(ValueError):
        Dataset('source', [bad])
