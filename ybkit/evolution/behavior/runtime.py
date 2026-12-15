"""One durable reservation per action. Planning and verification are independent ports."""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path
from typing import Callable, Mapping, Protocol

from ...core import YBSkillExecutor, YBSkillLoader
from ..data.model import Dataset, History, Observation, Proposal, Review, Step, Verdict

Program = Callable[[Proposal, list[Dataset]], Dataset]
Observer = Callable[[Proposal, Dataset], list[Observation]]
Verifier = Callable[[History, Proposal, Dataset, list[Observation]], Verdict]
Planner = Callable[[History], list[Proposal]]


class Checkpoints(Protocol):
    def read(self, run_id: str) -> str: ...

    def commit(self, run_id: str, expected: str | None, updated: str) -> None:
        """Atomically replace expected, or create if expected is None. Reject conflicts."""
        ...


class SQLiteCheckpoints:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS evolution (id TEXT PRIMARY KEY, body TEXT NOT NULL)')

    def read(self, run_id):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT body FROM evolution WHERE id=?', (run_id,)).fetchone()
        if row is None:
            raise KeyError(run_id)
        return row[0]

    def commit(self, run_id, expected, updated):
        with closing(sqlite3.connect(self.path)) as db, db:
            if expected is None:
                result = db.execute('INSERT OR IGNORE INTO evolution VALUES (?,?)', (run_id, updated))
            else:
                result = db.execute('UPDATE evolution SET body=? WHERE id=? AND body=?',
                                    (updated, run_id, expected))
            if result.rowcount != 1:
                raise RuntimeError('checkpoint conflict, reload before continuing')


class Evolution:
    def __init__(self, store: Checkpoints, programs: Mapping[str, Program],
                 observe: Observer, verifiers: Mapping[str, Verifier],
                 plan: Planner = lambda history: []):
        self.store, self.programs = store, programs
        self.observe, self.verifiers, self.plan = observe, verifiers, plan

    def start(self, history: History) -> None:
        text = history.dumps()
        History.loads(text)
        self.store.commit(history.run_id, None, text)

    def load(self, run_id: str) -> History:
        history = History.loads(self.store.read(run_id))
        if history.run_id != run_id:
            raise ValueError('checkpoint identity mismatch')
        return history

    def _save(self, before: History, **changes) -> History:
        after = replace(before, **changes)
        text = after.dumps()
        validated = History.loads(text)
        # A valid v1 snapshot may have whitespace or explicit default fields.
        # Check its content first, then CAS the exact bytes read to catch races.
        expected = before.dumps()
        stored = self.store.read(before.run_id)
        if stored != expected and History.loads(stored).dumps() != expected:
            raise RuntimeError('checkpoint conflict, reload before continuing')
        self.store.commit(before.run_id, stored, text)
        return validated

    def extend(self, history: History, proposals: list[Proposal], extra_steps: int = 0) -> History:
        if history.active is not None:
            raise RuntimeError('reconcile active step first')
        if type(extra_steps) is not int or extra_steps < 0:
            raise ValueError('invalid extra steps')
        return self._save(history, pending=history.pending + proposals,
                          budget=history.budget + extra_steps)

    def invalidate(self, history: History, target: str, reason: str) -> History:
        if history.active or history.needs_plan:
            raise RuntimeError('finish active step and planning before invalidation')
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError('expected invalidation reason')
        data = history.datasets()
        stale = dict(history.stale)
        for key in history.affected(target):
            if key in data:
                stale[key] = f'{target}: {reason}'
        return self._save(history, stale=stale)

    def confirm_seed(self, history: History, target: str, snapshot: Dataset) -> History:
        """Caller supplies a newly checked copy of the original seed."""
        import json
        if history.active or history.needs_plan:
            raise RuntimeError('finish active step and planning before confirmation')
        if target not in history.stale or target not in history.seeds:
            raise ValueError('expected stale seed')
        if json.dumps(asdict(snapshot), sort_keys=True) != json.dumps(
                asdict(history.seeds[target]), sort_keys=True):
            raise ValueError('changed seed requires a new run')
        stale = dict(history.stale)
        del stale[target]
        return self._save(history, stale=stale)

    def review(self, history: History, target: str, observations: list[Observation]) -> History:
        if history.active or history.needs_plan:
            raise RuntimeError('finish the active step and planning before review')
        step = next((s for s in history.steps if s.proposal.id == target), None)
        if step is None:
            raise KeyError(target)
        if any(k in history.stale for k in step.proposal.inputs):
            raise ValueError('revalidate stale inputs first')
        verify = self.verifiers[history.criterion]
        verdict = verify(deepcopy(history), deepcopy(step.proposal), deepcopy(step.output),
                         deepcopy(observations))
        review = Review(target, observations, verdict)
        stale = dict(history.stale)
        if verdict.status == 'pass':
            stale.pop(target, None)
        return self._save(history, reviews=history.reviews + [review], stale=stale)

    def reconcile(self, history: History, output: Dataset, observations: list[Observation],
                  seconds: float) -> History:
        """Complete an interrupted step using recovered facts without calling the program."""
        if history.active is None:
            raise ValueError('no active step')
        p = history.pending[0]
        verify = self.verifiers[history.criterion]
        verdict = verify(deepcopy(history), deepcopy(p), deepcopy(output), deepcopy(observations))
        step = Step(p, output, observations, verdict, seconds)
        # Preserve the evidence even when a planner fails or returns invalid proposals.
        return self._save(history, active=None, pending=history.pending[1:],
                          steps=history.steps + [step], needs_plan=True)

    def advance(self, run_id: str, limit: int = 1) -> History:
        if type(limit) is not int or limit < 1:
            raise ValueError('limit must be positive')
        h = self.load(run_id)
        if h.active is not None:
            raise RuntimeError(f'check external outcome and reconcile {h.active} before resuming')
        while True:
            if h.needs_plan:
                additions = self.plan(deepcopy(h))
                h = self._save(h, pending=h.pending + additions, needs_plan=False)
            if not limit or not h.pending or len(h.steps) >= h.budget:
                return h
            p = next((item for item in h.pending if all(k not in h.stale for k in item.inputs)), None)
            if p is None:
                return h
            program = self.programs[p.program]
            if h.criterion not in self.verifiers:
                raise KeyError(h.criterion)
            datasets = h.datasets()
            inputs = [deepcopy(datasets[k]) for k in p.inputs]
            h = self._save(h, active=p.id, pending=[p] + [q for q in h.pending if q.id != p.id])
            start = time.monotonic()
            output = program(deepcopy(p), inputs)
            elapsed = time.monotonic() - start
            observations = self.observe(deepcopy(p), deepcopy(output))
            h = self.reconcile(h, output, observations, elapsed)
            limit -= 1


def skill_program(executor: YBSkillExecutor) -> Program:
    """Run one raw skill record. Original JSON stays in the input dataset."""
    import json

    def run(proposal, inputs):
        if len(inputs) != 1 or len(inputs[0].rows) != 1:
            raise ValueError('expected one skill record')
        skill, error = YBSkillLoader().load_from_json(json.dumps(inputs[0].rows[0]))
        if skill is None:
            raise ValueError(error)
        outcome, failure, pid = executor.run_skill(skill)
        return Dataset('YBSkillExecutor', [{'outcome': outcome, 'proposition_id': pid,
                                            'failure': asdict(failure) if failure else None}])
    return run
