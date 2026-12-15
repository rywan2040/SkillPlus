"""Derive per-program measurements from sessions, without mixing goal scopes."""
import json
from copy import deepcopy

from ..data.model import Dataset, History, Proposal


def suggest(previous: History, target: History, candidate_id: str,
            allowed: set[str]) -> Proposal | None:
    """Replay only a single-input recipe, never a previous execution result.

    The caller opts in programs that accept raw inputs as well as refinements.
    Check the input schema supplied in scope and bind the new dataset id.
    """
    if previous.criterion != target.criterion or previous.goal != target.goal:
        return None
    if json.dumps(previous.scope, sort_keys=True) != json.dumps(target.scope, sort_keys=True):
        return None
    best = previous.best
    if (best is None or best.proposal.program not in allowed or
            len(best.proposal.inputs) != 1 or len(target.seeds) != 1 or
            target.seeds.keys() & target.stale.keys()):
        return None
    return Proposal(candidate_id, best.proposal.program, list(target.seeds),
                    params=deepcopy(best.proposal.params))


def measure(proposal: Proposal, inputs: list[Dataset]) -> Dataset:
    groups = {}
    seen = set()
    for dataset in inputs:
        for raw in dataset.rows:
            history = History.loads(json.dumps(raw, allow_nan=False))
            if history.run_id in seen:
                raise ValueError('duplicate run, select one checkpoint per run')
            seen.add(history.run_id)
            for step in history.current():
                dimensions = dict(scope=history.scope, criterion=history.criterion,
                                  goal=history.goal, program=step.proposal.program,
                                  params=step.proposal.params)
                key = json.dumps(dimensions, sort_keys=True)
                group = groups.setdefault(key, dict(**dimensions, attempts=0, passed=0,
                                                   failed=0, unknown=0, seconds=0.0))
                group['attempts'] += 1
                field = {'pass': 'passed', 'fail': 'failed', 'unknown': 'unknown'}[step.verdict.status]
                group[field] += 1
                group['seconds'] += step.seconds
    return Dataset('measure@1', list(groups.values()), {'runs': sorted(seen)})
