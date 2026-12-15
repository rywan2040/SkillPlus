"""Paired offline trials. The known screen contents serve as the independent oracle."""
import json
import time
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from demos.experiments.evolution import initial, observe, plan, render, verify
from ybkit.evolution import (Dataset, Evolution, Observation, Proposal, SQLiteCheckpoints,
                             enrich, observations, suggest)


def retry(history):
    step = history.steps[-1]
    if step.proposal.id != 'reused' or step.verdict.status != 'fail':
        return plan(history)
    row = evidence(history).rows[-1]
    if row.get('exit_code') == 0 and 'visible' in row and row['visible'] != step.output.rows:
        # Reuse the original data, not the possibly truncated display.
        return [Proposal('wrap', 'wrap@1', ['raw'], 'branch', 'reused',
                         {'width': history.scope['screen_width']})]
    return []


def wrap(proposal, inputs):
    width = proposal.params['width']
    lines = [[s[i:i + width] for i in range(0, len(s), width)]
             for s in dict.fromkeys(inputs[0].rows)]
    return Dataset('wrapped', lines, {'exit_code': 0})


def evidence(history):
    tools = observations(history, 'tool', ['exit_code'])
    screen = observations(history, 'simulated_screen', ['visible'])
    return enrich(Proposal('join', 'enrich@1', ['tool', 'screen'],
                           params={'key': 'step', 'fields': ['visible']}), [tools, screen])


def compare(history, expected):
    merged = evidence(history)
    return sum(row.get('exit_code') == 0 and 'visible' in row and row['visible'] != expected
               for row in merged.rows)


def screen_control():
    """Hold the program, inputs and exit code fixed across two screen widths."""
    p = Proposal('clean', 'lines@1', ['raw'], params={'deduplicate': True})
    output = render(p, [initial().seeds['raw']])
    results = []
    for width in (8, 4):
        h = replace(initial(), scope={'screen_width': width}, pending=[p])
        facts = observe(p, output, width=width)
        results.append(dict(width=width, exit_code=facts[0].facts['exit_code'],
                            tool_only=verify(h, p, output, facts[:1]).status,
                            with_screen=verify(h, p, output, facts).status,
                            visible=facts[1].facts['visible']))
    return results


def benchmark(path):
    store = SQLiteCheckpoints(path)
    programs = {'lines@1': render, 'inline@1': render, 'wrap@1': wrap}
    training = Evolution(store, programs, observe, {'visible@1': verify}, plan)
    training.start(initial())
    prior = training.advance('report', 3)
    results = []
    # Each tuple includes the expected visible lines, independent of the verifier.
    for case, rows, width, expected in [
        ('same', ['build', 'test', 'build'], 8, ['build', 'test']),
        ('transfer', ['lint', 'run', 'lint'], 8, ['lint', 'run']),
        ('new_input', ['long-title', 'test'], 8, ['long-title', 'test']),
        ('narrow', ['build', 'test', 'build'], 4, ['build', 'test']),
        ('missing', ['build', 'test', 'build'], 8, ['build', 'test']),
        ('regression', ['build', 'test', 'build'], 8, ['build', 'test']),
    ]:
        def capture(p, data):
            if p.program == 'wrap@1':
                visible = [''.join(part[:width] for part in row) for row in data.rows]
                return [Observation('tool', time.time(), dict(data.meta)),
                        Observation('simulated_screen', time.time(), {'visible': visible})]
            facts = observe(p, data, width=width)
            return facts[:1] if case == 'missing' else facts

        for mode in ('cold', 'reuse', 'retry'):
            h = replace(initial(), run_id=f'{case}-{mode}', scope={'screen_width': width},
                        seeds={'raw': Dataset('report', rows)})
            candidate = suggest(prior, h, 'reused', {'lines@1'}) if mode != 'cold' else None
            if candidate:
                h = replace(h, pending=[candidate])
            engine = Evolution(store, programs, capture, {'visible@1': verify},
                               retry if mode == 'retry' else plan)
            engine.start(h)
            h = engine.advance(h.run_id, h.budget)
            if case == 'regression' and h.best:
                best = h.best
                h = engine.review(h, best.proposal.id, [Observation(
                    'simulated_screen', best.observations[-1].at + 1, {'visible': []})])
            best = h.best
            visible = next((o.facts['visible'] for o in best.observations
                            if o.source == 'simulated_screen'), None) if best else None
            results.append(dict(case=case, mode=mode, proposed=bool(candidate),
                                calls=len(h.steps), accepted=best is not None,
                                mismatches=compare(h, expected),
                                false_accept=bool(best and visible != expected),
                                unknown=sum(s.verdict.status == 'unknown' for s in h.current()),
                                program_seconds=sum(s.seconds for s in h.steps)))
    return results


def cli():
    with TemporaryDirectory() as tmp:
        print(json.dumps(benchmark(Path(tmp) / 'benchmark.db'), indent=2))


if __name__ == '__main__':
    cli()
