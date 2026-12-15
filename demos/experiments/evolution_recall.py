"""Offline semantic and graph recall with safe reuse proposals."""
from dataclasses import replace
from tempfile import TemporaryDirectory

from demos.experiments.evolution import initial, plan
from demos.experiments.evolution_adaptation import engine, run
from ybkit.evolution import SQLiteCheckpoints, recall


def demo(directory):
    run(directory)
    source = engine(SQLiteCheckpoints(f'{directory}/source.db'), 8, plan)
    source.start(initial())
    previous = source.advance('report', 3)
    target = replace(initial(), run_id='recall-target')
    result = recall(target, [previous], query='去重的报告',
                    concepts={'dedup': ['去重', '消除重复']},
                    descriptions={'lines@1': 'deduplication text renderer'},
                    allowed={'lines@1', 'inline@1'})
    for item in result.rows:
        print(item['kind'], item['id'], item.get('score'), item.get('proposal'), item['links'])


def cli():
    with TemporaryDirectory() as directory:
        demo(directory)


if __name__ == '__main__':
    cli()
