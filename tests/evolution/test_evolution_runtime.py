import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from demos.evolution import initial, observe, plan, render, verify
from demos.evolution_benchmark import benchmark
from ybkit import (YBActionExecution, YBBehaviorRegistry, YBFilePropositionStore,
                   YBPerception, YBSkillExecutor, YBSkillState, YBTraceLog)
from ybkit.evolution import (Dataset, Evolution, History, Observation, Proposal,
                             SQLiteCheckpoints, Verdict, measure, skill_program, suggest)


def engine(tmp_path, program=render, planner=plan):
    return Evolution(SQLiteCheckpoints(tmp_path / 'run.db'),
                     {'lines@1': program, 'inline@1': program}, observe,
                     {'visible@1': verify}, planner)


def test_paired_trials(tmp_path):
    trials = benchmark(tmp_path / 'bench.db')
    assert len(trials) == 18
    for row in trials:
        assert not row['false_accept']
        assert row['accepted'] == (row['case'] in ('same', 'transfer') or
                                   (row['case'], row['mode']) == ('new_input', 'retry'))
        assert bool(row['unknown']) == (row['case'] == 'missing')
        if row['case'] == 'narrow':
            assert not row['proposed']
    assert [r['calls'] for r in trials if r['case'] == 'same'] == [3, 1, 1]
    assert [r['calls'] for r in trials if r['case'] == 'new_input'] == [3, 1, 2]
    assert [r['mismatches'] for r in trials if r['case'] == 'transfer'] == [2, 0, 0]
    assert [r['mismatches'] for r in trials if r['case'] == 'regression'] == [3, 1, 1]


def test_two_processes_resume_without_replay(tmp_path):
    def invoke(n):
        return json.loads(subprocess.check_output(
            [sys.executable, '-m', 'demos.evolution', '--db', str(tmp_path / 'run.db'),
             '--steps', str(n)], cwd=Path(__file__).resolve().parents[2]))
    first = invoke(1)
    assert first['best'] is None and first['pending'] == ['compact', 'clean']
    last = invoke(2)
    assert last['best'] == 'clean' and last['steps'] == ['draft', 'compact', 'clean']
    assert last['visible'][1] == ['build te']
    assert invoke(3) == last


def test_review_reopens_evaluation_and_history_becomes_input(tmp_path):
    e = engine(tmp_path)
    e.start(initial())
    h = e.advance('report', 3)
    assert h.best.proposal.id == 'clean'
    h = e.review(h, 'clean', [Observation('simulated_screen', 10, {'visible': []})])
    assert h.best is None and h.steps[-1].verdict.status == 'pass'
    assert e.load('report') == h
    e.programs['count'] = lambda p, ds: Dataset('stats', [len(ds[0].rows[0]['steps'])])
    e.observe = lambda p, d: [Observation('stats', 11, {'count': d.rows[0]})]
    e.verifiers['count'] = lambda *args: Verdict('unknown', 0, 'analysis only')
    e.start(History('meta', 'count', {}, 'count', {'session': h.as_dataset()},
                    [Proposal('total', 'count', ['session'])], 1))
    assert e.advance('meta').steps[0].output.rows == [3]


def test_stop_and_extend_and_reject_stale_state(tmp_path):
    e = engine(tmp_path)
    e.start(replace(initial(), budget=1))
    h = e.advance('report', 100)
    assert len(h.steps) == 1 and len(h.pending) == 2
    assert engine(tmp_path).advance('report') == h
    e.extend(h, [], extra_steps=2)
    with pytest.raises(RuntimeError, match='conflict'):
        e.extend(h, [], extra_steps=2)
    assert e.advance('report', 2).best is not None


def test_measured_reuse_and_continuation_after_success(tmp_path):
    e = engine(tmp_path)
    e.start(initial())
    cold = e.advance('report', 3)
    winner = cold.best.proposal
    target = replace(initial(), run_id='repeat', pending=[])
    assert suggest(cold, target, 'reused', set()) is None
    assert suggest(cold, replace(target, scope={'screen_width': 4}), 'x', {'lines@1'}) is None
    warm_start = suggest(cold, target, 'reused', {'lines@1'})
    e.start(replace(target, pending=[warm_start]))
    warm = e.advance('repeat')
    assert warm.best.output == cold.best.output and len(warm.steps) == 1 < len(cold.steps)
    more = Proposal('refine', winner.program, ['reused'], 'deepen', 'reused', winner.params)
    e.extend(warm, [more])
    refined = e.advance('repeat')
    assert len(refined.steps) == 2 and refined.best.proposal.id == 'reused'
    refined = e.review(refined, 'reused', [Observation('simulated_screen', 20, {'visible': []})])
    assert refined.best.proposal.id == 'refine'
    query = Proposal('summary', 'measure@1', ['cold', 'warm'])
    stats = measure(query, [cold.as_dataset(), refined.as_dataset()])
    clean = next(r for r in stats.rows if r['params'].get('deduplicate'))
    assert (clean['attempts'], clean['passed'], clean['failed']) == (3, 2, 1)
    with pytest.raises(ValueError, match='duplicate run'):
        measure(query, [warm.as_dataset(), refined.as_dataset()])
    changed = replace(target, run_id='changed', seeds={'raw': Dataset('report', ['very-long-title'])})
    proposed = suggest(cold, changed, 'reuse', {'lines@1'})
    e.start(replace(changed, pending=[proposed]))
    assert e.advance('changed').best is None


def test_program_interruption_needs_reconciliation(tmp_path):
    def crash(*args):
        raise OSError('unknown effect')
    e = engine(tmp_path, crash)
    e.start(initial())
    with pytest.raises(OSError):
        e.advance('report')
    with pytest.raises(RuntimeError, match='reconcile'):
        engine(tmp_path).advance('report')
    h = e.load('report')
    recovered = e.reconcile(h, Dataset('recovered', []), [], 2)
    assert recovered.steps[0].verdict.status == 'unknown'
    assert e.advance('report').active is None


def test_planner_failure_does_not_replay_program(tmp_path):
    def crash(h):
        raise RuntimeError('planner unavailable')
    broken = engine(tmp_path, planner=crash)
    broken.start(initial())
    with pytest.raises(RuntimeError, match='planner unavailable'):
        broken.advance('report')
    h = broken.load('report')
    assert h.needs_plan and len(h.steps) == 1
    assert engine(tmp_path).advance('report').steps[1].proposal.id == 'compact'


def test_real_legacy_executor_and_foreign_fields(tmp_path):
    class World(YBActionExecution, YBPerception):
        def __init__(self):
            self.state = YBSkillState()
            self.state.set_bool('ok', False)

        def observe(self):
            return self.state, None

        def execute(self, action, state):
            self.state.set_bool('ok', True)
            return True, None

    world = World()
    executor = YBSkillExecutor(world, world, YBFilePropositionStore(tmp_path / 'props'),
                               YBBehaviorRegistry(), None, YBTraceLog(tmp_path / 'trace'))
    raw = {'name': 's', 'goal': 'goal', 'vendor': {'extra': [False, 1]},
           'actions': [{'name': 'a', 'post': 'ok == true'}], 'fallback_order': ['a']}
    def visible_goal(h, p, d, observations):
        displayed = observations[0].facts.get('visible') == h.scope['expected']
        return Verdict('pass' if displayed else 'fail', float(displayed), 'visible status')

    e = Evolution(SQLiteCheckpoints(tmp_path / 'legacy.db'), {'legacy@1': skill_program(executor)},
                  lambda p, d: [Observation('simulated_screen', 1, {'visible': []})],
                  {'status@1': visible_goal})
    e.start(History('report', 'display status', {'expected': ['ok']}, 'status@1',
                    {'raw': Dataset('vendor', [raw])}, [Proposal('run', 'legacy@1', ['raw'])], 1))
    h = e.advance('report')
    assert h.steps[0].output.rows[0]['outcome'] == 'Succeeded'
    assert h.best is None and h.seeds['raw'].rows == [raw]
    assert e.review(h, 'run', [Observation('simulated_screen', 2, {'visible': ['ok']})]).best
