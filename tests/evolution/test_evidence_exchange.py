from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json

import pytest

from ybkit.core import YBPropositionStatus
from ybkit.evolution import Dataset, EvidenceExchange, Proposal


def join(exchange, rows=None, source=None, fields=None):
    proposal = Proposal('join', 'exchange@1', ['target', 'input'],
                        params={'key': 'id', 'fields': fields or ['x']})
    return exchange(proposal, [Dataset('target', rows or [{'id': 1}]),
                               Dataset('input', source or [])])


def accept(*args):
    return True


def test_native_issues_and_replay(tmp_path):
    ex = EvidenceExchange(tmp_path, 'r', 'v1')
    args = ([{'id': 1, 'y': None}], [{'id': 1, 'x': 0, 'y': 1, 'z': False},
            {'id': 1, 'x': False}], ['x', 'y', 'z', 'w'])
    base = join(ex, *args)
    assert base.rows == [{'id': 1, 'y': None, 'z': False}]
    restart = EvidenceExchange(tmp_path, 'r', 'v1')
    assert join(restart, *args) == base
    requests = restart.requests().rows
    assert [r['status'] for r in requests] == ['conflict', 'retained_conflict', 'missing']
    assert len(requests[0]['sources']) == 2
    proof = Dataset('audit', [{'id': 1, 'x': False, 'y': None, 'w': 'ok'}])
    batch = {r['id']: proof for r in requests}
    result = restart.resolve(base, batch, accept)
    assert result.rows[0]['x'] is False and result.rows[0]['w'] == 'ok'
    assert 'x' not in base.rows[0]
    assert join(ex, *args) == base and ex.requests().rows == []
    assert ex.resolve(base, batch, accept) == result
    for p in ex.store.snapshot():
        assert p.status == YBPropositionStatus.CLOSED
        assert json.loads(p.convergence_path)['source'] == 'audit'


@pytest.mark.parametrize('source,rows,verdict', [
    ('input', [{'id': 1, 'x': 3}], True), ('audit', [], True),
    ('audit', [{'id': True, 'x': 1}], True), ('audit', [{'id': '1', 'x': 1}], True),
    ('audit', [{'id': 1, 'x': v} for v in (0, 0, False)], True),
    ('audit', [{'id': 1, 'x': 1}], False), ('audit', [{'id': 1, 'x': 1}], 'unknown')])
def test_inadequate_evidence(tmp_path, source, rows, verdict):
    ex = EvidenceExchange(tmp_path, 'r', 'v1')
    base = join(ex)
    key, = base.meta['skillplus.issues@1']
    assert ex.resolve(base, {key: Dataset(source, rows)}, lambda *_: verdict) == base
    assert len(ex.requests().rows) == 1


def test_retained_and_inherited(tmp_path):
    ex = EvidenceExchange(tmp_path, 'r', 'v1')
    base = join(ex, [{'id': 1, 'x': False}], [{'id': 1, 'x': 0}])
    key, = base.meta['skillplus.issues@1']
    assert ex.resolve(base, {key: Dataset('audit', [{'id': 1, 'x': 0}])}, accept) == base
    proposal = Proposal('join', 'exchange@1', ['target', 'input'],
                        params={'key': 'id', 'fields': ['x']})
    assert ex(proposal, [base, Dataset('input', [])]).meta['skillplus.issues@1'] == []
    assert len(ex.requests().rows) == 1


def test_scope_and_snapshot(tmp_path):
    ex = EvidenceExchange(tmp_path, 'r', 'v1')
    base = join(ex, [{'id': 1}, {'id': 1}, {'id': '1'}], fields=['x', 'y'])
    assert len(set(base.meta['skillplus.issues@1'])) == 6
    for run, criterion in [('other', 'v1'), ('r', 'v2')]:
        other = EvidenceExchange(tmp_path, run, criterion)
        assert not other.requests().rows
        with pytest.raises(ValueError):
            other.resolve(base, {}, accept)
    changed = deepcopy(base)
    changed.rows[0]['id'] = 2
    with pytest.raises(ValueError):
        ex.resolve(changed, {}, accept)


def test_concurrent_decisions(tmp_path):
    def attempt(value):
        ex = EvidenceExchange(tmp_path, 'r', 'v1')
        base = join(ex)
        key, = base.meta['skillplus.issues@1']
        return ex.resolve(base, {key: Dataset('audit', [{'id': 1, 'x': value}])}, accept)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(attempt, [1, 2]))
    assert sum('x' in result.rows[0] for result in results) == 1
    assert len(EvidenceExchange(tmp_path, 'r', 'v1').store.snapshot()) == 1
