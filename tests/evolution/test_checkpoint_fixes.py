import json

import pytest

from ybkit.evolution import Dataset, Evolution, History, SQLiteCheckpoints


def snapshot():
    return History('r', 'goal', {}, 'check', {'a': Dataset('seed', [])}, [], 1)


def test_formatted_checkpoint_supports_updates_and_conflicts(tmp_path):
    db = SQLiteCheckpoints(tmp_path / 'runs.db')
    engine = Evolution(db, {}, None, {})
    data = json.loads(snapshot().dumps())
    data['stale'] = {}
    db.commit('r', None, json.dumps(data, indent=2, sort_keys=True))
    first, second = engine.load('r'), engine.load('r')
    updated = engine.extend(first, [], extra_steps=2)
    assert updated.budget == 3
    with pytest.raises(RuntimeError, match='conflict'):
        engine.extend(second, [], extra_steps=1)
    assert engine.load('r') == updated


@pytest.mark.parametrize('field', ['pending', 'reviews', 'steps'])
@pytest.mark.parametrize('bad', [{}, ''])
def test_history_rejects_non_array_sequences(field, bad):
    data = json.loads(snapshot().dumps())
    data[field] = bad
    with pytest.raises(ValueError):
        History.loads(json.dumps(data))


def test_history_rejects_non_array_step_observations():
    data = json.loads(snapshot().dumps())
    data['steps'] = [dict(proposal=dict(id='s', program='p', inputs=['a']),
                          output=dict(source='p', rows=[]), observations={}, seconds=0,
                          verdict=dict(status='unknown', score=0, reason='no evidence'))]
    with pytest.raises(ValueError):
        History.loads(json.dumps(data))
