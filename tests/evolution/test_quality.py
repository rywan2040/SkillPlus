import pytest

from demos.evolution_pipeline import pipeline
from ybkit.evolution import Dataset, evaluate_quality


BASE = Dataset('base', [dict(id='a', group='A', x=0, label='a'),
                        dict(id='b', group='B', x=10, label='b')])
TEST = Dataset('test', [dict(id='t', group='T', x=4, label='a')])


def child(key, x, **changes):
    return {**dict(id=key, group='B', parent='b', x=x, label='b'), **changes}


def test_pipeline_positive_duplicate_and_withdrawal(tmp_path):
    result = pipeline(tmp_path / 'pipeline.db')
    assert [r['accuracy'] for r in result['before']] == [.5, 1, 1]
    assert [r['delta'] for r in result['before']] == [0, .5, 0]
    assert result['before'][2]['duplicate_rate'] == 1
    assert [r['invalid'] for r in result['after']] == [0, 1, 1]
    assert [r['gain'] for r in result['after']] == [0, 0, 0]


def test_negative_gain_and_recursive_recovery():
    first = Dataset('bad', [child('c', 1)])
    second = Dataset('repair', [child('d', 19, parent='c')])
    rows = evaluate_quality(BASE, [first, second], TEST).rows
    assert [r['gain'] for r in rows] == [0, -1, 0]
    assert rows[2]['delta'] == 1 and rows[2]['train_size'] == 4


def test_conflicts_and_invalid_lineage():
    first = Dataset('mixed', [child('c', 2), child('d', 2, label='a'), child('e', 0),
                              child('f', 1, group='A'), child('g', 3, parent='c')])
    rows = evaluate_quality(BASE, [first, Dataset('next', [child('h', 9, parent='c')])], TEST).rows
    assert rows[1]['conflict_rate'] == .6 and rows[1]['invalid'] == 2
    assert rows[2]['invalid'] == 1 and rows[2]['train_size'] == 2


@pytest.mark.parametrize('sample', [child('c', 4), child('c', 3, group='T'), child('t', 3),
                                    child('c', True), child('c', 3, origin='missing')])
def test_reject_leaks_and_invalid_data(sample):
    with pytest.raises(ValueError):
        evaluate_quality(BASE, [Dataset('batch', [sample])], TEST)
