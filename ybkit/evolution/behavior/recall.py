"""Deterministic local retrieval over history snapshots and live evidence requests."""
import re
import unicodedata
from collections.abc import Iterable
from copy import deepcopy
from dataclasses import asdict

from ..data.issues import EvidenceExchange
from ..learning.metrics import suggest
from ..data.model import Dataset, History, _text


def _normalize(text):
    return unicodedata.normalize('NFKC', text).casefold().replace('_', ' ')


def _terms(text, concepts):
    text = _normalize(text)
    terms = set()
    for word in re.findall(r'[\u3400-\u9fff]+|[a-z0-9]+', text):
        if word[0] >= '\u3400':
            terms.update(word[i:i + 2] for i in range(len(word) - 1))
        else:
            terms.add(word)
    for name, aliases in concepts.items():
        if any(re.search(r'(?<![a-z0-9])' + re.escape(_normalize(a)) + r'(?![a-z0-9])', text)
               for a in [name, *aliases]):
            terms.add('concept:' + name)
    return terms


def recall(target: History, histories: Iterable[History], *, query: str | None = None,
           exchanges: Iterable[EvidenceExchange] = (), concepts: dict[str, list[str]] | None = None,
           descriptions: dict[str, str] | None = None, allowed: Iterable[str] = (),
           limit: int = 10) -> Dataset:
    """Rank direct text matches and one-hop links. Recipes require exact compatibility."""
    query = target.goal if query is None else query
    if not _text(query) or type(limit) is not int or limit < 1:
        raise ValueError('expected query and positive limit')
    concepts = {} if concepts is None else concepts
    descriptions = {} if descriptions is None else descriptions
    for name, aliases in concepts.items():
        if not _text(name) or type(aliases) is not list or not all(map(_text, aliases)):
            raise ValueError('expected concept names and lists of phrases')
    if isinstance(allowed, str):
        raise ValueError('expected a collection of program IDs')
    allowed = set(allowed)
    terms = _terms(query, concepts)
    runs = {}
    nodes, links, direct = {}, {}, {}

    def add(key, row, texts):
        matches = set()
        for text in texts:
            matches.update(terms & _terms(text, concepts))
            if _normalize(text) == _normalize(query):
                matches.add('match:exact')
        nodes[key] = dict(row, terms=sorted(matches), links=[])
        if matches:
            direct[key] = len(matches) / (len(terms) + 1)

    def connect(a, b, relation):
        if b in nodes:
            links.setdefault(a, set()).add((b, relation))
            links.setdefault(b, set()).add((a, relation))

    for h in histories:
        if h.run_id in runs:
            raise ValueError('select one snapshot per run')
        runs[h.run_id] = h
        best = h.best
        for ref, data in h.seeds.items():
            description = data.meta.get('description')
            add((h.run_id, 'dataset', ref),
                dict(run_id=h.run_id, kind='dataset', id=ref, source=data.source,
                     criterion=h.criterion, proposal=None),
                [data.source, description if _text(description) else ''])
        for dimension, value in h.scope.items():
            add((h.run_id, 'scope', dimension),
                dict(run_id=h.run_id, kind='scope', id=dimension, criterion=h.criterion,
                     value=deepcopy(value), proposal=None), [dimension, str(value)])
        for step in h.current():
            p = step.proposal
            key = (h.run_id, 'step', p.id)
            row = dict(run_id=h.run_id, kind='step', id=p.id, program=p.program,
                       status=step.verdict.status, criterion=h.criterion, proposal=None)
            add(key, row, [h.goal, p.id, p.program, descriptions.get(p.program, ''),
                           step.output.source, step.verdict.reason])
            if p.parent:
                connect(key, (h.run_id, 'step', p.parent), p.relation)
            for ref in p.inputs:
                kind = 'dataset' if ref in h.seeds else 'step'
                connect(key, (h.run_id, kind, ref), 'input')
            if best and best.proposal.id == p.id and h.run_id != target.run_id:
                nodes[key]['best'] = True

    for exchange in exchanges:
        for issue in exchange.requests().rows:
            run, identifier = issue['run_id'], issue['id']
            key = (run, 'issue', identifier)
            if key in nodes:
                continue
            add(key, dict(run_id=run, kind='issue', id=identifier, status='open',
                          criterion=issue['criterion'], field=issue['field'], proposal=None),
                [issue['field'], issue['key'], issue['status'], *issue['origins'],
                 str(issue['value']) if issue['key'] == 'dimension' else ''])
            if run in runs and runs[run].criterion == issue['criterion']:
                step_key = (run, 'step', issue['step'])
                if step_key in nodes:
                    output = runs[run].datasets()[issue['step']]
                    if identifier in output.meta.get('skillplus.issues@1', []):
                        connect(key, step_key, 'issue')
                if issue['key'] == 'dimension' and issue['value'] in runs[run].scope:
                    connect(key, (run, 'scope', issue['value']), 'environment')

    hits = []
    for key, row in nodes.items():
        neighbors = [(k, rel) for k, rel in sorted(links.get(key, ())) if k in direct]
        if key not in direct and not neighbors:
            continue
        row['links'] = [dict(kind=k[1], id=k[2], relation=rel) for k, rel in neighbors]
        row['score'] = direct.get(key) or max(direct[k] for k, _ in neighbors) / 2
        hits.append(row)
    hits.sort(key=lambda r: (-r['score'], not r.get('best'), r['run_id'], r['kind'], r['id']))
    used = set(target.datasets()) | {p.id for p in target.pending}
    for index, row in enumerate(hits):
        if row.get('best'):
            name = f'recall-{index}'
            while name in used:
                name += '-next'
            proposal = suggest(runs[row['run_id']], target, name, allowed)
            if proposal:
                row['proposal'] = asdict(proposal)
    hits.sort(key=lambda r: r['proposal'] is None)
    return Dataset('recall@1', hits[:limit], {'target': target.run_id, 'query': query})
