from dataclasses import replace

import pytest

from demos.evolution import initial, plan
from demos.evolution_adaptation import engine, measurement, run
from ybkit.evolution import (Dataset, EvidenceExchange, Proposal, SQLiteCheckpoints,
                             recall, suggest)


@pytest.fixture
def histories(tmp_path):
    out = run(tmp_path)
    assert out[2]['program'] == 'wrap@1'
    assert out[3]['program'] == 'lines@1'
    store = engine(SQLiteCheckpoints(tmp_path / 'source.db'), 8, plan)
    original = initial()
    store.start(original)
    original = store.advance('report', 3)
    wide = replace(initial(), run_id='target-wide')
    narrow = replace(initial(), run_id='target-narrow', scope={'screen_width': 4})
    return original, wide, narrow


def test_semantic_query_alias_and_exact_guard(histories):
    old, target, narrow = histories
    result = recall(target, [old], query='消除重复的报告',
                    concepts={'dedup': ['消除重复', '去重', 'deduplication']},
                    descriptions={'lines@1': 'deduplication renderer'},
                    allowed={'lines@1', 'inline@1'})
    assert result.rows
    assert any('concept:dedup' in row['terms'] for row in result.rows)
    best = next(row for row in result.rows if row.get('best'))
    assert best['proposal']['program'] == 'lines@1'
    assert suggest(old, narrow, 'no', {'lines@1'}) is None


def test_relationship_recall_without_program_leak(histories):
    old, target, _ = histories
    result = recall(target, [old], query='draft', limit=20)
    assert any(row['id'] == 'draft' for row in result.rows)
    child = next(row for row in result.rows if row['id'] == 'clean')
    assert any(ref['id'] == 'draft' and ref['relation'] == 'deepen' for ref in child['links'])
    linked = recall(target, [old], query='clean', allowed=set())
    assert all(row['proposal'] is None for row in linked.rows)


def test_cross_environment_is_recall_only(histories):
    old, _, narrow = histories
    result = recall(narrow, [old], query='窄屏适应', concepts={'screen': ['窄屏']},
                    descriptions={'lines@1': 'screen renderer'}, allowed={'lines@1'})
    assert any(row['run_id'] == old.run_id for row in result.rows)
    assert all(row['proposal'] is None for row in result.rows)


def test_open_environment_issue_recall(tmp_path, histories):
    old, _, target = histories
    exchange = EvidenceExchange(tmp_path, target.run_id, target.criterion)
    changed = replace(initial(), run_id=target.run_id, scope={'screen_width': 4})
    probe = measurement(target.run_id, 4)
    from ybkit.evolution import confirm_environment
    assert confirm_environment(old, changed, exchange, {'screen_width'}, None,
                               lambda *_: True) is None
    result = recall(changed, [old, changed], exchanges=[exchange], query='screen width')
    issue = next(row for row in result.rows if row['kind'] == 'issue')
    assert issue['field'] == 'value' and issue['status'] == 'open'
    assert any(ref['relation'] == 'environment' for ref in issue['links'])
    assert probe.rows[0]['value'] == 4


def test_input_dataset_link(histories):
    old, target, _ = histories
    result = recall(target, [old], query='report', descriptions={'lines@1': 'report'})
    dataset = next(row for row in result.rows if row['kind'] == 'dataset' and row['id'] == 'raw')
    assert any(ref['relation'] == 'input' and ref['id'] == 'draft' for ref in dataset['links'])


@pytest.mark.parametrize('query,limit', [('', 10), ('ok', 0)])
def test_invalid_query(histories, query, limit):
    _, target, _ = histories
    with pytest.raises(ValueError):
        recall(target, [], query=query, limit=limit)
