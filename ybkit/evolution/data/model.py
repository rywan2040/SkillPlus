"""Versioned, JSON-only history. No dependency on an executor or storage engine."""
from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field
from typing import Any


def _check(ok, message):
    if not ok:
        raise ValueError(message)


def _text(value):
    return type(value) is str and bool(value.strip())


def _number(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _json(value):
    # json.dumps silently coerces tuples and non-string keys. Refuse that loss.
    if type(value) is dict:
        for key, item in value.items():
            _check(type(key) is str, 'expected string key')
            _json(item)
    elif type(value) is list:
        for item in value:
            _json(item)
    else:
        _check(type(value) in (str, int, bool, type(None)) or
               (type(value) is float and math.isfinite(value)), 'expected JSON value')


@dataclass(frozen=True)
class Dataset:
    source: str
    rows: list[Any]
    meta: dict = field(default_factory=dict)

    def __post_init__(self):
        _check(_text(self.source) and type(self.rows) is list and type(self.meta) is dict,
               'invalid dataset')
        _json(self.rows)
        _json(self.meta)


@dataclass(frozen=True)
class Observation:
    source: str
    at: float
    facts: dict

    def __post_init__(self):
        _check(_text(self.source) and _number(self.at) and type(self.facts) is dict,
               'invalid observation')
        _json(self.facts)


@dataclass(frozen=True)
class Proposal:
    id: str
    program: str
    inputs: list[str]
    relation: str = 'root'
    parent: str | None = None
    params: dict = field(default_factory=dict)

    def __post_init__(self):
        _check(_text(self.id) and _text(self.program) and type(self.params) is dict,
               'invalid proposal')
        _check(type(self.inputs) is list and self.inputs and all(map(_text, self.inputs)),
               'expected input ids')
        _check((self.relation == 'root' and self.parent is None) or
               (self.relation in ('branch', 'deepen') and _text(self.parent)), 'invalid lineage')
        _json(self.params)


@dataclass(frozen=True)
class Verdict:
    status: str
    score: float
    reason: str

    def __post_init__(self):
        _check(self.status in ('pass', 'fail', 'unknown') and _text(self.reason) and
               _number(self.score) and self.score <= 1, 'invalid verdict')


@dataclass(frozen=True)
class Step:
    proposal: Proposal
    output: Dataset
    observations: list[Observation]
    verdict: Verdict
    seconds: float

    def __post_init__(self):
        _check(isinstance(self.proposal, Proposal) and isinstance(self.output, Dataset)
               and isinstance(self.verdict, Verdict) and _number(self.seconds), 'invalid step')
        _check(type(self.observations) is list and all(isinstance(o, Observation)
               for o in self.observations), 'invalid observations')
        if self.verdict.status == 'pass':
            _check(any(o.facts for o in self.observations), 'pass requires evidence')


@dataclass(frozen=True)
class Review:
    target: str
    observations: list[Observation]
    verdict: Verdict

    def __post_init__(self):
        _check(_text(self.target) and isinstance(self.verdict, Verdict) and
               type(self.observations) is list and self.observations and
               all(isinstance(o, Observation) for o in self.observations) and
               any(o.facts for o in self.observations), 'review requires evidence')


@dataclass(frozen=True)
class History:
    run_id: str
    goal: str
    scope: dict
    criterion: str
    seeds: dict[str, Dataset]
    pending: list[Proposal]
    budget: int
    steps: list[Step] = field(default_factory=list)
    reviews: list[Review] = field(default_factory=list)
    active: str | None = None
    needs_plan: bool = False
    version: int = 1
    stale: dict[str, str] = field(default_factory=dict)

    def __post_init__(self):
        _check(type(self.version) is int and self.version == 1, 'unsupported history version')
        _check(all(map(_text, (self.run_id, self.goal, self.criterion))) and
               type(self.scope) is dict, 'invalid goal scope')
        _json(self.scope)
        _check(type(self.seeds) is dict and self.seeds and all(
            _text(k) and isinstance(d, Dataset) for k, d in self.seeds.items()), 'invalid seeds')
        _check(type(self.steps) is list and all(isinstance(s, Step) for s in self.steps)
               and type(self.pending) is list and all(isinstance(p, Proposal) for p in self.pending) and
               type(self.budget) is int and self.budget >= len(self.steps), 'invalid budget')
        _check(type(self.needs_plan) is bool and (not self.needs_plan or
               (self.steps and self.active is None)), 'invalid planning state')
        _check(self.active is None or (self.pending and self.pending[0].id == self.active
               and len(self.steps) < self.budget), 'invalid active step')
        available = set(self.seeds)
        ids = set(available)
        programs = {}
        for index, item in enumerate([s.proposal for s in self.steps] + self.pending):
            _check(item.id not in ids, 'duplicate id')
            _check(available.issuperset(item.inputs), 'unavailable input')
            if item.parent is not None:
                _check(item.parent in programs, 'unavailable parent')
            if item.relation == 'deepen':
                _check(item.parent in item.inputs and programs[item.parent] == item.program,
                       'deepen must consume parent and retain program')
            ids.add(item.id)
            if index < len(self.steps):
                programs[item.id] = item.program
                available.add(item.id)
        _check(type(self.reviews) is list and all(isinstance(r, Review) and r.target in programs
               for r in self.reviews), 'unknown review target')
        _check(type(self.stale) is dict and all(_text(k) and k in available and _text(v)
               for k, v in self.stale.items()), 'invalid stale data')
        for step in self.steps:
            if self.stale.keys() & set(step.proposal.inputs):
                _check(step.proposal.id in self.stale, 'incomplete invalidation')
        if self.active:
            _check(not self.stale.keys() & set(self.pending[0].inputs), 'stale active input')

    def affected(self, target: str) -> list[str]:
        """Include the root and pending descendants in topological order."""
        if target not in self.datasets():
            raise KeyError(target)
        found = {target: None}
        for p in [s.proposal for s in self.steps] + self.pending:
            if any(k in found for k in p.inputs):
                found[p.id] = None
        return list(found)

    def current(self) -> list[Step]:
        """Apply the latest review without rewriting the original record."""
        from dataclasses import replace
        latest = {r.target: r for r in self.reviews}
        result = []
        for step in self.steps:
            key = step.proposal.id
            if key in latest:
                review = latest[key]
                step = replace(step, verdict=review.verdict, observations=review.observations)
            if key in self.stale:
                step = replace(step, verdict=Verdict('unknown', 0, self.stale[key]))
            result.append(step)
        return result

    @property
    def best(self) -> Step | None:
        return max((s for s in self.current() if s.verdict.status == 'pass'),
                   key=lambda s: s.verdict.score, default=None)

    def as_dataset(self) -> Dataset:
        """A full run can become input to a higher-level program."""
        return Dataset('history@1', [json.loads(self.dumps())], {'run_id': self.run_id})

    def datasets(self) -> dict[str, Dataset]:
        return {**self.seeds, **{s.proposal.id: s.output for s in self.steps}}

    def dumps(self) -> str:
        data = asdict(self)
        if not self.stale:  # Preserve byte-for-byte CAS compatibility with v1 snapshots.
            del data['stale']
        return json.dumps(data, allow_nan=False, separators=(',', ':'))

    @classmethod
    def loads(cls, text: str) -> History:
        def unique(pairs):
            obj = dict(pairs)
            _check(len(pairs) == len(obj), 'duplicate JSON key')
            return obj

        data = json.loads(text, object_pairs_hook=unique)
        try:
            _check(data['version'] == 1, 'unsupported history version')
            for key in ('pending', 'reviews', 'steps'):
                _check(type(data[key]) is list, f'invalid {key} array')
            data['seeds'] = {k: Dataset(**v) for k, v in data['seeds'].items()}
            data['pending'] = [Proposal(**p) for p in data['pending']]
            for i, raw in enumerate(data['reviews']):
                _check(type(raw['observations']) is list, 'invalid observations array')
                raw['observations'] = [Observation(**o) for o in raw['observations']]
                raw['verdict'] = Verdict(**raw['verdict'])
                data['reviews'][i] = Review(**raw)
            for i, raw in enumerate(data['steps']):
                _check(type(raw['observations']) is list, 'invalid observations array')
                raw['proposal'] = Proposal(**raw['proposal'])
                raw['output'] = Dataset(**raw['output'])
                raw['observations'] = [Observation(**o) for o in raw['observations']]
                raw['verdict'] = Verdict(**raw['verdict'])
                data['steps'][i] = Step(**raw)
            return cls(**data)
        except (TypeError, KeyError, AttributeError) as exc:
            raise ValueError('invalid history structure') from exc
