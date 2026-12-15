"""Bounded program synthesis for lists of strings, with a single holdout check."""
from dataclasses import dataclass
from itertools import product

from ..data.model import Dataset, Proposal, _text


_OPS = {
    'strip': lambda rows: [x.strip() for x in rows],
    'lower': lambda rows: [x.lower() for x in rows],
    'upper': lambda rows: [x.upper() for x in rows],
    'drop_empty': lambda rows: [x for x in rows if x],
    'deduplicate': lambda rows: list(dict.fromkeys(rows)),
    'sort': sorted,
    'reverse': lambda rows: rows[::-1],
}
_MAX_DEPTH = 8


@dataclass(frozen=True)
class SynthesisResult:
    status: str
    attempts: int
    proposal: Proposal | None = None


def _strings(rows):
    if type(rows) is not list or not all(type(x) is str for x in rows):
        raise ValueError('expected a list of strings')
    return rows


def _apply(ops, rows):
    for op in ops:
        rows = _OPS[op](rows)
    return rows


def run_behavior(proposal: Proposal, inputs: list[Dataset]) -> Dataset:
    """Execute only the versioned instruction set, including on checkpoint replay."""
    ops = proposal.params.get('ops')
    if (proposal.program != 'behavior@1' or len(proposal.inputs) != 1 or len(inputs) != 1
            or set(proposal.params) != {'ops'} or type(ops) is not list
            or not 1 <= len(ops) <= _MAX_DEPTH
            or any(type(op) is not str or op not in _OPS for op in ops)):
        raise ValueError('invalid behavior@1 program')
    return Dataset('behavior@1', _apply(ops, _strings(inputs[0].rows)))


def _examples(data):
    if not data.rows:
        raise ValueError('expected nonempty examples')
    examples = {}
    for row in data.rows:
        if type(row) is not dict or not {'input', 'output'} <= row.keys():
            raise ValueError('expected input and output')
        key = tuple(_strings(row['input']))
        value = _strings(row['output'])
        if examples.setdefault(key, value) != value:
            raise ValueError('conflicting examples')
    return examples


def synthesize(train: Dataset, validation: Dataset, *, step_id: str = 'generated',
               input_id: str = 'raw', budget: int = 256, max_depth: int = 3) -> SynthesisResult:
    """Search shortest first. Validation may veto the first fit, never guide the search."""
    if (type(budget) is not int or budget < 1 or type(max_depth) is not int
            or not 1 <= max_depth <= _MAX_DEPTH or not _text(step_id)
            or not _text(input_id) or step_id == input_id):
        raise ValueError('invalid synthesis bounds or identifiers')
    fit, holdout = _examples(train), _examples(validation)
    if fit.keys() & holdout.keys():
        raise ValueError('overlapping training and validation inputs')
    attempts = 0
    for depth in range(1, max_depth + 1):
        for ops in product(_OPS, repeat=depth):
            if attempts == budget:
                return SynthesisResult('exhausted', attempts)
            attempts += 1
            if any(_apply(ops, list(x)) != y for x, y in fit.items()):
                continue
            candidate = Proposal(step_id, 'behavior@1', [input_id], params={'ops': list(ops)})
            for x, y in holdout.items():
                if run_behavior(candidate, [Dataset(validation.source, list(x))]).rows != y:
                    return SynthesisResult('rejected', attempts)
            return SynthesisResult('verified', attempts, candidate)
    return SynthesisResult('no_match', attempts)
