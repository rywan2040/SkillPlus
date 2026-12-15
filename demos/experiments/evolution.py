"""Offline UI simulation. Repeat the command with the same database to resume."""
import argparse
import json
import time

from ybkit.evolution import (Dataset, Evolution, History, Observation, Proposal,
                             SQLiteCheckpoints, Verdict)


def initial():
    return History('report', '让读者看到完整且无重复的报告', {'screen_width': 8}, 'visible@1',
                   {'raw': Dataset('report', ['build', 'test', 'build'])},
                   [Proposal('draft', 'lines@1', ['raw'])], budget=3)


def render(proposal, inputs):
    rows = inputs[0].rows
    if proposal.params.get('deduplicate'):
        rows = list(dict.fromkeys(rows))
    if proposal.program == 'inline@1':
        rows = [' '.join(rows)]
    return Dataset('renderer', rows, {'exit_code': 0})


def observe(proposal, output, *, width=8):
    return [Observation('tool', time.time(), dict(output.meta)),
            Observation('simulated_screen', time.time(),
                        {'visible': [line[:width] for line in output.rows]})]


def verify(history, proposal, output, observations):
    visible = next((o.facts['visible'] for o in observations
                    if o.source == 'simulated_screen'), None)
    if visible is None:
        return Verdict('unknown', 0, '缺少界面证据')
    expected = list(dict.fromkeys(history.seeds['raw'].rows))
    if visible != expected:
        return Verdict('fail', 0, '内容截断或重复')
    return Verdict('pass', 1, '界面按原顺序显示每一项且只显示一次')


def plan(history):
    step = history.steps[-1]
    if step.proposal.id == 'draft' and step.verdict.status == 'fail':
        return [Proposal('compact', 'inline@1', ['raw'], 'branch', 'draft'),
                Proposal('clean', 'lines@1', ['draft'], 'deepen', 'draft', {'deduplicate': True})]
    return []


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', default='workspace/demos/evolution/report.sqlite')
    parser.add_argument('--steps', type=int, default=1)
    args = parser.parse_args()
    from functools import partial
    engine = Evolution(SQLiteCheckpoints(args.db), {'lines@1': render, 'inline@1': render},
                       partial(observe, width=initial().scope['screen_width']), {'visible@1': verify}, plan)
    try:
        engine.load('report')
    except KeyError:
        engine.start(initial())
    h = engine.advance('report', args.steps)
    print(json.dumps({'steps': [s.proposal.id for s in h.steps],
                      'visible': [s.observations[-1].facts['visible'] for s in h.steps],
                      'pending': [p.id for p in h.pending],
                      'best': h.best.proposal.id if h.best else None}, ensure_ascii=False))


def cli():
    main()


if __name__ == '__main__':
    cli()
