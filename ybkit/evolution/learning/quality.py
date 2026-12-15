"""Offline recursive-data ablation on a fixed, source-separated holdout."""
from collections import defaultdict
from fractions import Fraction

from ..data.model import Dataset, History, _check, _text


def _sample(row):
    _check(type(row) is dict and all(_text(row.get(k)) for k in ('id', 'group', 'label'))
           and type(row.get('x')) is int, 'invalid sample')
    return row['id'], row['group'], row['x'], row['label']


def _fit(train):
    classes = defaultdict(list)
    for x, label in train.items():
        classes[label].append(x)
    _check(len(classes) >= 2, 'baseline requires two classes')
    return {label: Fraction(sum(values), len(values)) for label, values in classes.items()}


def evaluate_quality(baseline: Dataset, generations: list[Dataset], holdout: Dataset,
                     *, history: History | None = None) -> Dataset:
    """Fit nearest class means from scratch after each cumulative addition."""
    origins = history.datasets() if history is not None else {}
    stale = history.stale if history is not None else {}
    test, groups, ids = {}, set(), set()
    for row in holdout.rows:
        key, group, x, label = _sample(row)
        origin = row.get('origin')
        if origin is not None:
            _check(_text(origin) and origin in origins and origin not in stale, 'invalid holdout origin')
        _check(key not in ids and x not in test and row.get('parent') is None,
               'duplicate or derived holdout')
        test[x] = label
        groups.add(group)
        ids.add(key)
    _check(test, 'empty holdout')
    accepted, train, report = {}, {}, []
    for depth, batch in enumerate([baseline, *generations]):
        counts = dict(invalid=0, duplicates=0, conflicts=0, added=0)
        candidates = defaultdict(list)
        for row in batch.rows:
            key, group, x, label = _sample(row)
            _check(key not in ids and group not in groups and x not in test,
                   'duplicate id or holdout leakage')
            ids.add(key)
            parent = row.get('parent')
            _check(_text(parent) if depth else parent is None, 'invalid sample parent')
            origin = row.get('origin')
            if origin is not None:
                _check(_text(origin) and origin in origins, 'unknown data origin')
            if ((depth and accepted.get(parent) != group) or
                    origin in stale):
                counts['invalid'] += 1
                continue
            candidates[x].append((key, group, label))

        for x, samples in candidates.items():
            labels = {s[2] for s in samples}
            if x not in train and len(labels) > 1:
                counts['conflicts'] += len(samples)
                continue
            for key, group, label in samples:
                if x in train:
                    counts['duplicates' if train[x] == label else 'conflicts'] += 1
                else:
                    train[x] = label
                    accepted[key] = group
                    counts['added'] += 1

        centers = _fit(train)
        correct = sum(min(centers, key=lambda k: (abs(centers[k] - x), k)) == label
                      for x, label in test.items())
        accuracy = correct / len(test)
        # Only round for JSON output, after comparing exact distances.
        reported = {k: v.numerator if v.denominator == 1 else float(v)
                    for k, v in centers.items()}
        size = len(batch.rows)
        report.append(dict(generation=depth, source=batch.source, size=size, **counts,
                           duplicate_rate=counts['duplicates'] / size if size else 0,
                           conflict_rate=counts['conflicts'] / size if size else 0,
                           train_size=len(train), centers=reported, accuracy=accuracy,
                           gain=accuracy - report[0]['accuracy'] if report else 0,
                           delta=accuracy - report[-1]['accuracy'] if report else 0))
    return Dataset('quality@1', report, {'holdout': holdout.source, 'test_size': len(test),
                                         'model': 'nearest-centroid@1'})
