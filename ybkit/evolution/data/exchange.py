"""Explicit, field-scoped enrichment of record datasets."""
import json
from collections import defaultdict
from copy import deepcopy

from .model import Dataset, History, Proposal, _text


def _token(value):
    # Python equality would collapse False and 0, including inside nested values.
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(',', ':'))


def _fields(names):
    if (type(names) is not list or not names or
            not all(type(k) is str and k.strip() for k in names) or len(set(names)) != len(names)):
        raise ValueError('expected a nonempty list of distinct field names')
    return names


def enrich(proposal: Proposal, inputs: list[Dataset]) -> Dataset:
    """Fill requested gaps in the first input. Sources must agree for each key/field."""
    return _exchange(proposal, inputs)[0]


def _exchange(proposal: Proposal, inputs: list[Dataset]) -> tuple[Dataset, list[dict]]:
    """Return current changes separately from inherited provenance."""
    if len(inputs) < 2 or len(inputs) != len(proposal.inputs):
        raise ValueError('expected target and at least one source with matching input ids')
    key = proposal.params.get('key')
    fields = _fields(proposal.params.get('fields'))
    if type(key) is not str or not key.strip() or key in fields:
        raise ValueError('invalid join key')
    target = inputs[0]
    if key == 'step' and any('run_id' in d.meta for d in inputs):
        scope = target.meta.get('run_id')
        if not _text(scope) or any(d.meta.get('run_id') != scope for d in inputs):
            raise ValueError('step keys require the same run_id')
    values = defaultdict(dict)
    for index, data in enumerate(inputs):
        for pos, row in enumerate(data.rows):
            if type(row) is not dict or type(row.get(key)) not in (str, int) or row[key] == '':
                raise ValueError('expected object rows with a nonempty string or integer join key')
            if index == 0:
                continue
            for field in fields:
                if field in row:
                    ref = {'input': proposal.inputs[index], 'source': data.source, 'row': pos}
                    if 'run_id' in data.meta:
                        ref['run_id'] = deepcopy(data.meta['run_id'])
                    if data.meta.get('projection') == 'observations@1':
                        ref['at'] = data.meta['observed_at'][pos]
                    variants = values[row[key], field]
                    variants.setdefault(_token(row[field]), []).append(ref)

    rows = deepcopy(target.rows)
    changes = []
    for pos, row in enumerate(rows):
        for field in fields:
            variants = values.get((row[key], field), {})
            if field in row:
                if not variants or set(variants) == {_token(row[field])}:
                    continue
                status = 'retained_conflict'
            elif not variants:
                status = 'missing'
            elif len(variants) > 1:
                status = 'conflict'
            else:
                row[field] = json.loads(next(iter(variants)))
                status = 'filled'
            changes.append({'row': pos, 'field': field, 'status': status,
                            'sources': [ref for refs in variants.values() for ref in refs]})
    meta = deepcopy(target.meta)
    if changes:
        log = meta.setdefault('skillplus.exchange@1', [])
        if type(log) is not list:
            raise ValueError('reserved exchange metadata must be a list')
        event = {'step': proposal.id, 'target': proposal.inputs[0], 'key': key, 'changes': changes}
        if not log or log[-1] != event:
            log.append(event)
    return Dataset(target.source, rows, meta), changes


def observations(history: History, source: str, fields: list[str]) -> Dataset:
    """Project the current evidence for a single run, without exporting other facts."""
    fields = _fields(fields)
    if 'step' in fields:
        raise ValueError('step is reserved for the join key')
    rows, times = [], []
    latest = {}
    for record in [*history.steps, *history.reviews]:
        batch = [obs for obs in record.observations if obs.source == source]
        if batch:
            step_id = record.proposal.id if hasattr(record, 'proposal') else record.target
            latest[step_id] = batch
    for step in history.steps:
        if step.proposal.id in history.stale:
            continue
        for obs in latest.get(step.proposal.id, []):
            facts = {k: deepcopy(obs.facts[k]) for k in fields if k in obs.facts}
            rows.append({'step': step.proposal.id, **facts})
            times.append(obs.at)
    return Dataset(source, rows, {'run_id': history.run_id, 'observed_at': times,
                                  'projection': 'observations@1'})
