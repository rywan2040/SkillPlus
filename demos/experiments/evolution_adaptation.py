"""Offline environment adaptation with a separate simulated display probe."""
import json
import time
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from demos.experiments.evolution import initial, observe, plan, render, verify
from demos.experiments.evolution_benchmark import evidence, wrap
from ybkit.evolution import (Dataset, EvidenceExchange, Evolution, Observation, Proposal,
                             SQLiteCheckpoints, confirm_environment, suggest)


def measurement(run_id, width):
    return Dataset('display_probe', [{'dimension': 'screen_width', 'value': width}],
                   {'run_id': run_id})


def adapt(previous, history, exchange, probe):
    if history.best or history.pending or len(history.steps) != 1 or history.budget < 2:
        return []
    step = history.current()[0]
    if step.proposal.id != 'draft' or step.verdict.status != 'fail':
        return []
    row = evidence(history).rows[-1]
    width = history.scope.get('screen_width')
    if (type(width) is not int or width <= 0 or row.get('exit_code') != 0
            or row.get('visible') == step.output.rows
            or row.get('visible') != [s[:width] for s in step.output.rows]):
        return []
    confirmed = confirm_environment(previous, history, exchange, {'screen_width'}, probe,
                                    lambda issue, base, data: data.source == 'display_probe')
    if confirmed is None:
        return []
    return [Proposal('adapt', 'wrap@1', ['raw'], 'branch', 'draft',
                     {'width': confirmed.rows[0]['value']})]


def engine(store, width, planner, screen=True):
    def capture(p, output):
        if p.program == 'wrap@1':
            visible = [''.join(part[:width] for part in row) for row in output.rows]
            facts = [Observation('tool', time.time(), dict(output.meta)),
                     Observation('simulated_screen', time.time(), {'visible': visible})]
        else:
            facts = observe(p, output, width=width)
        return facts if screen else facts[:1]

    return Evolution(store, {'lines@1': render, 'inline@1': render, 'wrap@1': wrap},
                     capture, {'visible@1': verify}, planner)


def run(directory):
    store = SQLiteCheckpoints(Path(directory) / 'runs.db')
    wide = engine(store, 8, plan)
    wide.start(initial())
    prior = wide.advance('report', 3)
    target = replace(initial(), run_id='narrow', scope={'screen_width': 4})
    exchange = EvidenceExchange(directory, target.run_id, target.criterion)
    probe = measurement(target.run_id, 4)
    narrow = engine(store, 4, lambda h: adapt(prior, h, exchange, probe))
    narrow.start(target)
    adapted = narrow.advance(target.run_id, 3)
    histories = [prior, adapted]
    for previous, width in [(adapted, 4), (prior, 8)]:
        fresh = replace(initial(), run_id=f'replay-{width}', scope={'screen_width': width})
        candidate = suggest(previous, fresh, 'reused', {'lines@1', 'wrap@1'})
        replay = engine(store, width, plan)
        replay.start(replace(fresh, pending=[candidate] if candidate else fresh.pending))
        histories.append(replay.advance(fresh.run_id, 3))
    return [{'run': h.run_id, 'calls': len(h.steps),
             'program': h.best.proposal.program if h.best else None,
             'visible': h.best.observations[-1].facts['visible'] if h.best else None}
            for h in histories]


def cli():
    with TemporaryDirectory() as directory:
        print(json.dumps(run(directory), indent=2))


if __name__ == '__main__':
    cli()
