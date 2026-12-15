"""Require evidence for explicitly adaptable changes before proposing a branch."""
from collections.abc import Callable
from copy import deepcopy

from ..data.exchange import _token
from ..data.issues import EvidenceExchange
from ..data.model import Dataset, History, Proposal


def confirm_environment(previous: History, target: History, exchange: EvidenceExchange,
                        allowed: set[str], probe: Dataset | None,
                        verify: Callable[[dict, Dataset, Dataset], bool]) -> Dataset | None:
    """Return verified differences only. Probe rows contain dimension and value."""
    if (previous.run_id == target.run_id or previous.best is None
            or previous.goal != target.goal or previous.criterion != target.criterion
            or previous.scope.keys() != target.scope.keys()):
        return None
    if exchange.run_id != target.run_id or exchange.criterion != target.criterion:
        raise ValueError('environment exchange must match target run and criterion')
    changed = sorted(k for k in target.scope if _token(previous.scope[k]) != _token(target.scope[k]))
    if not changed or not set(changed) <= allowed:
        return None

    def dimensions(h):
        return Dataset('scope', [{'dimension': k, 'value': deepcopy(h.scope[k])} for k in changed],
                       {'run_id': h.run_id, 'goal': h.goal, 'scope': deepcopy(h.scope)})

    proposal = Proposal('environment', 'scope@1', ['current', 'previous'],
                        params={'key': 'dimension', 'fields': ['value']})
    base = exchange(proposal, [dimensions(target), dimensions(previous)])
    ids = base.meta['skillplus.issues@1']
    if probe is None or probe.meta.get('run_id') != target.run_id:
        return None
    # Bind each decision to just its dimension. Adding another measurement
    # must not change the evidence digest of an already confirmed dimension.
    proofs = {}
    for identifier, key in zip(ids, changed):
        rows = [row for row in probe.rows if type(row) is dict and row.get('dimension') == key]
        proofs[identifier] = Dataset(probe.source, rows, probe.meta)
    result = exchange.resolve(base, proofs, verify)
    if len(result.meta.get('skillplus.resolutions@1', [])) != len(changed):
        return None
    return result
