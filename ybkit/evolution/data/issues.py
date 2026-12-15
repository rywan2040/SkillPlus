"""Opt-in exchange program backed by a dedicated native proposition file."""
from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path

from ...core import (YBContextFingerprint, YBFilePropositionStore, YBOpenProposition,
                    YBPropositionStatus)
from .exchange import _exchange, _token
from .model import Dataset, Proposal, _text


def _digest(value):
    return sha256(_token(value).encode()).hexdigest()


class EvidenceExchange:
    """Bind one run and criterion to an exchange Program and its evidence queue."""

    def __init__(self, directory: str | Path, run_id: str, criterion: str):
        if not _text(run_id) or not _text(criterion):
            raise ValueError('expected run and criterion identifiers')
        self.run_id = run_id
        self.criterion = criterion
        self.store = YBFilePropositionStore(Path(directory) / 'evidence.ndjson')

    def __call__(self, proposal: Proposal, inputs: list[Dataset]) -> Dataset:
        result, changes = _exchange(proposal, inputs)
        if proposal.params['key'] == 'step' and result.meta.get('run_id') != self.run_id:
            raise ValueError('step evidence requires the bound run_id')
        batch = _digest([asdict(proposal), [asdict(d) for d in inputs]])
        meta = result.meta
        meta.pop('skillplus.issues@1', None)
        meta['skillplus.batch@1'] = batch
        if type(meta.get('skillplus.resolutions@1', [])) is not list:
            raise ValueError('reserved resolutions metadata must be a list')
        base = _digest(asdict(result))
        pending = []
        for change in changes:
            if change['status'] == 'filled':
                continue
            key = proposal.params['key']
            state = dict(change, run_id=self.run_id, criterion=self.criterion,
                         batch=batch, base=base, step=proposal.id, target=proposal.inputs[0],
                         key=key, value=result.rows[change['row']][key],
                         origins=[d.source for d in inputs])
            identifier = 'evidence@1:' + _digest(state)
            fp = YBContextFingerprint(identifier, state)
            pending.append(YBOpenProposition(identifier, fp))
        if pending:
            self.store.register_missing(pending)
        meta['skillplus.issues@1'] = [p.identifier for p in pending]
        return result

    def _records(self):
        for p in self.store.snapshot():
            state = p.fingerprint.state_snapshot
            if (state.get('run_id') == self.run_id and state.get('criterion') == self.criterion
                    and p.identifier == 'evidence@1:' + _digest(state)):
                yield p, state

    def requests(self) -> Dataset:
        """Expose unresolved requirements as input to a planner."""
        return Dataset('evidence.requests@1', [dict(state, id=p.identifier)
                       for p, state in self._records() if p.status == YBPropositionStatus.OPEN])

    def resolve(self, base: Dataset, evidence: dict[str, Dataset],
                verify: Callable[[dict, Dataset, Dataset], bool]) -> Dataset:
        """Apply a batch to the original exchange output. Replay with the same inputs."""
        meta = deepcopy(base.meta)
        ids = meta.pop('skillplus.issues@1', None)
        digest = _digest(asdict(Dataset(base.source, base.rows, meta)))
        # The base digest excludes IDs. Compare the full registration order,
        # including closed records, before allowing any partial evidence writes.
        records = {p.identifier: state for p, state in self._records()
                   if state['base'] == digest}
        if ids != list(records):
            raise ValueError('wrong scope or modified exchange output')
        if not evidence.keys() <= records.keys():
            raise ValueError('unrelated evidence ID')
        rows = deepcopy(base.rows)
        accepted = []
        for identifier in ids:
            if identifier not in evidence:
                continue
            issue, data = records[identifier], evidence[identifier]
            if data.source in issue['origins']:
                continue
            key, field, pos = issue['key'], issue['field'], issue['row']
            if key == 'step' and data.meta.get('run_id') != self.run_id:
                continue
            matches = [n for n, row in enumerate(data.rows) if type(row) is dict
                       and _token(row.get(key)) == _token(issue['value']) and field in row]
            if len({_token(data.rows[n][field]) for n in matches}) != 1:
                continue
            value = data.rows[matches[0]][field]
            if field in rows[pos] and _token(rows[pos][field]) != _token(value):
                continue
            request = dict(issue, id=identifier)
            if verify(deepcopy(request), deepcopy(base), deepcopy(data)) is not True:
                continue
            path = dict(id=identifier, source=data.source, rows=matches,
                        evidence=_digest(asdict(data)), criterion=self.criterion)
            if self.store.converge_once(identifier, _token(path)):
                rows[pos][field] = deepcopy(value)
                accepted.append(path)
        if not accepted:
            return base
        meta = deepcopy(base.meta)
        meta.setdefault('skillplus.resolutions@1', []).extend(accepted)
        return Dataset(base.source, rows, meta)
