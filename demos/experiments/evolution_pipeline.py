"""Run with python -m demos.evolution_pipeline."""
import argparse
import json
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from ybkit.evolution import (Dataset, Evolution, History, Observation, SQLiteCheckpoints,
                             Verdict, evaluate_quality, run_behavior, synthesize)


from ybkit.workspace import Workspace


def pipeline(path, *, export=None):
    fit = Dataset('examples', [{'input': [' A ', 'a'], 'output': ['a']}])
    check = Dataset('validation', [{'input': [' B ', 'b'], 'output': ['b']}])
    result = synthesize(fit, check)
    if result.proposal is None:
        raise RuntimeError(result.status)

    def verify(h, p, output, observations):
        ok = observations[0].facts['rows'] == h.scope['expected']
        return Verdict('pass' if ok else 'fail', float(ok), 'normalized sample')

    engine = Evolution(SQLiteCheckpoints(path), {'behavior@1': run_behavior},
                       lambda p, d: [Observation('reader', 1, {'rows': d.rows})], {'exact': verify})
    engine.start(History('demo', 'normalize', {'expected': ['8 a']}, 'exact',
                         {'raw': Dataset('raw', [' 8 A ', '8 a'])}, [result.proposal], 1))
    h = engine.advance('demo')
    if h.best is None:
        raise RuntimeError('output failed verification')
    x, label = h.best.output.rows[0].split()
    base = Dataset('original', [dict(id='a', group='left', x=0, label='a'),
                                dict(id='b', group='right', x=10, label='b')])
    test = Dataset('independent', [dict(id='t1', group='test', x=6, label='a'),
                                   dict(id='t2', group='test', x=9, label='b')])
    first = dict(id='c', group='left', x=int(x), label=label, parent='a', origin=h.best.proposal.id)
    batches = [Dataset('normalized', [first]),
               Dataset('copy', [dict(first, id='d', parent='c', origin=None)])]
    before = evaluate_quality(base, batches, test, history=h)
    h = engine.invalidate(h, 'raw', 'source withdrawn')
    after = evaluate_quality(base, batches, test, history=h)
    if export is not None:
        for kind, data in [('raw', h.seeds['raw']), ('training', base),
                           ('training', batches[0]), ('training', batches[1]),
                           ('evaluation', test), ('evaluation', before), ('evaluation', after)]:
            name = 'before' if data is before else 'after' if data is after else data.source
            with (export.dataset_dir(kind) / f'{name}.json').open('x', encoding='utf-8') as out:
                json.dump(asdict(data), out, ensure_ascii=False, indent=2)
    return dict(ops=result.proposal.params['ops'], attempts=result.attempts,
                before=before.rows, stale=h.stale, after=after.rows)


def cli():
    parser = argparse.ArgumentParser()
    parser.add_argument('--export', type=Path, help='new output directory for this experiment')
    args = parser.parse_args()
    if args.export is not None:
        args.export.mkdir(parents=True, exist_ok=False)
        paths = Workspace.open(args.export)
        print(json.dumps(pipeline(paths.sessions / 'demo.db', export=paths), indent=2))
        return
    with TemporaryDirectory() as folder:
        print(json.dumps(pipeline(Path(folder) / 'demo.db'), indent=2))


if __name__ == '__main__':
    cli()
