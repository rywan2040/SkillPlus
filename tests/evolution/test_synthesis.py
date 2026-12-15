import pytest

from ybkit.evolution.model import Dataset
from ybkit.evolution.model import History, Observation, Verdict
from ybkit.evolution.runtime import Evolution, SQLiteCheckpoints
from ybkit.evolution.synthesis import run_behavior, synthesize


def test_synthesize_generalizes_to_holdout_and_returns_program():
    train = Dataset('pairs', [
        {'input': [' A ', 'a', ' B '], 'output': ['a', 'b']},
        {'input': [' X ', 'Y', 'x'], 'output': ['x', 'y']},
    ])
    validation = Dataset('holdout', [{'input': [' C ', 'c'], 'output': ['c']}])
    result = synthesize(train, validation, budget=256)
    assert result.status == 'verified'
    assert result.proposal.program == 'behavior@1'
    assert result.proposal.inputs == ['raw']
    output = run_behavior(result.proposal, [Dataset('raw', [' D ', 'd', 'E'])])
    assert output.rows == ['d', 'e']
    assert result.attempts <= 256


def test_validation_vetoes_training_fit_without_searching_for_holdout_fit():
    train = Dataset('pairs', [{'input': [' A '], 'output': ['A']}])
    validation = Dataset('holdout', [{'input': [' B '], 'output': ['wrong']}])
    result = synthesize(train, validation, budget=32)
    assert result.status == 'rejected'
    assert result.proposal is None


def test_budget_and_no_match_are_distinct():
    train = Dataset('pairs', [{'input': ['A'], 'output': ['unreachable']}])
    validation = Dataset('holdout', [{'input': ['B'], 'output': ['B']}])
    assert synthesize(train, validation, budget=2).status == 'exhausted'
    result = synthesize(train, validation, budget=100, max_depth=1)
    assert result.status == 'no_match'
    assert result.attempts == 7


def test_training_duplicates_and_conflicting_inputs():
    train = Dataset('pairs', [
        {'input': ['A'], 'output': ['a']},
        {'input': ['A'], 'output': ['a']},
    ])
    holdout = Dataset('holdout', [{'input': ['B'], 'output': ['b']}])
    assert synthesize(train, holdout).status == 'verified'
    conflict = Dataset('pairs', [
        {'input': ['A'], 'output': ['a']},
        {'input': ['A'], 'output': ['A']},
    ])
    with pytest.raises(ValueError, match='conflicting'):
        synthesize(conflict, holdout)


def test_refuse_overlap_and_untrusted_generated_instructions():
    data = Dataset('pairs', [{'input': ['A'], 'output': ['a']}])
    with pytest.raises(ValueError, match='overlapping'):
        synthesize(data, data)
    bad = type('Proposal', (), {'program': 'behavior@1', 'inputs': ['raw'],
                                'params': {'ops': ["__import__('os')"]}})()
    with pytest.raises(ValueError, match='invalid'):
        run_behavior(bad, [Dataset('raw', ['A'])])


@pytest.mark.parametrize('kwargs', [
    {'budget': 0}, {'max_depth': 0}, {'max_depth': 9}, {'step_id': ''}, {'input_id': ''},
])
def test_refuse_invalid_limits(kwargs):
    train = Dataset('pairs', [{'input': ['A'], 'output': ['a']}])
    holdout = Dataset('holdout', [{'input': ['B'], 'output': ['b']}])
    with pytest.raises(ValueError):
        synthesize(train, holdout, **kwargs)


def test_refuse_malformed_examples():
    train = Dataset('pairs', [{'input': ['A'], 'output': [1]}])
    holdout = Dataset('holdout', [{'input': ['B'], 'output': ['b']}])
    with pytest.raises(ValueError, match='list of strings'):
        synthesize(train, holdout)


def test_generated_proposal_roundtrips_through_persistent_runtime(tmp_path):
    train = Dataset('pairs', [{'input': [' A ', 'a'], 'output': ['a']}])
    validation = Dataset('holdout', [{'input': [' B ', 'b'], 'output': ['b']}])
    result = synthesize(train, validation)
    history = History('synthesis-run', 'normalize and deduplicate list',
                      {'expected': ['c', 'd']}, 'exact@1',
                      {'raw': Dataset('raw', [' C ', 'c', ' D '])},
                      [result.proposal], 1)

    def observe(proposal, output):
        return [Observation('test', 1, {'rows': output.rows})]

    def verify(history, proposal, output, observations):
        ok = output.rows == history.scope['expected']
        return Verdict('pass' if ok else 'fail', 1 if ok else 0, 'independent expected output check')

    db = SQLiteCheckpoints(tmp_path / 'evolution.db')
    engine = Evolution(db, {'behavior@1': run_behavior}, observe,
                       {'exact@1': verify})
    engine.start(history)
    completed = engine.advance(history.run_id, 1)
    assert completed.steps[0].output.rows == ['c', 'd']
    assert completed.best.proposal.id == result.proposal.id
    resumed = Evolution(db, {'behavior@1': run_behavior}, observe,
                        {'exact@1': verify}).load(history.run_id)
    assert resumed.dumps() == completed.dumps()
