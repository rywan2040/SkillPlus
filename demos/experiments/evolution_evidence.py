"""Offline evidence requests, restart and verification."""
from tempfile import TemporaryDirectory

from ybkit.evolution import Dataset, EvidenceExchange, Proposal


def run(directory):
    exchange = EvidenceExchange(directory, 'report', 'audit@1')
    proposal = Proposal('join', 'exchange@1', ['report', 'a', 'b'],
                        params={'key': 'id', 'fields': ['title', 'count']})
    base = exchange(proposal, [Dataset('report', [{'id': 1}]),
                               Dataset('a', [{'id': 1, 'count': 2}]),
                               Dataset('b', [{'id': 1, 'count': 3}])])
    exchange = EvidenceExchange(directory, 'report', 'audit@1')
    requests = exchange.requests().rows
    print('open', [(r['field'], r['status']) for r in requests])
    audit = Dataset('audit', [{'id': 1, 'title': 'build', 'count': 2}])

    def verify(issue, original, evidence):
        return evidence.source == 'audit' and evidence.rows == [
            {'id': issue['value'], 'title': 'build', 'count': 2}]

    result = exchange.resolve(base, {r['id']: audit for r in requests}, verify)
    print('verified', result.rows, 'remaining', len(exchange.requests().rows))


def cli():
    with TemporaryDirectory() as directory:
        run(directory)


if __name__ == '__main__':
    cli()
