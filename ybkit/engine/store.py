from __future__ import annotations

import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .types import YBPropositionStatus
from .propositions import YBContextFingerprint, YBOpenProposition
from .storage import _atomic_write_lines, _file_lock

_TERMINAL = (YBPropositionStatus.CLOSED, YBPropositionStatus.ABANDONED)


# ---------------------------------------------------------------------------
# Proposition store (ndjson). Query has no side effects; recall is explicit.
# ---------------------------------------------------------------------------

class YBFilePropositionStore:
    """ndjson proposition store with in-process + cross-process locking.

    Writes are serialized by an RLock (threads) and an OS file lock (processes),
    then committed with atomic os.replace so a reader never sees a half-written
    line. Every mutation reloads from disk first, so two store instances over
    the same file cannot silently overwrite each other's feedback.
    """

    def __init__(self, url: str | Path, recall_threshold: float = 0.50) -> None:
        self._url = Path(url)
        self._threshold = recall_threshold
        self._items: dict[str, YBOpenProposition] = {}
        self._thread_lock = threading.RLock()
        with self._locked():
            self._load_locked()

    @contextmanager
    def _locked(self) -> Iterator[None]:
        with _file_lock(self._url, self._thread_lock):
            yield

    def _load_locked(self) -> None:
        loaded: dict[str, YBOpenProposition] = {}
        self._unparsed: list[str] = []
        if self._url.exists():
            # NDJSON records are separated only by LF. str.splitlines() also
            # splits on valid text characters such as U+2028 inside JSON data.
            for line in self._url.read_text(encoding="utf-8").split("\n"):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                    if not isinstance(row["id"], str) or not row["id"]:
                        raise ValueError("invalid proposition ID")
                    p = YBOpenProposition.from_dict(row)
                    loaded[p.identifier] = p
                except (ValueError, KeyError, TypeError, AttributeError):
                    # Keep damaged lines verbatim for recovery on subsequent writes.
                    self._unparsed.append(line)
        self._items = loaded

    def _persist_locked(self) -> None:
        _atomic_write_lines(
            self._url,
            [json.dumps(p.to_dict(), ensure_ascii=False) for p in self._items.values()]
            + self._unparsed,
        )

    def snapshot(self) -> list[YBOpenProposition]:
        with self._locked():
            self._load_locked()
            return list(self._items.values())

    def register_open_proposition(self, p: YBOpenProposition) -> None:
        self.register_missing([p])

    def register_missing(self, proposals: list[YBOpenProposition]) -> None:
        """Insert exact IDs once, preserving feedback and terminal decisions on replay."""
        with self._locked():
            self._load_locked()
            before = len(self._items)
            for p in proposals:
                self._items.setdefault(p.identifier, p)
            if len(self._items) != before:
                self._persist_locked()
                for p in proposals:
                    if self._items[p.identifier] is p:
                        p._remember_progress()

    def converge_once(self, identifier: str, path: str) -> bool:
        """Accept the first resolution or an identical replay, never replace it."""
        with self._locked():
            self._load_locked()
            p = self._items[identifier]
            if p.status == YBPropositionStatus.CLOSED:
                return p.convergence_path == path
            if p.status != YBPropositionStatus.OPEN:
                return False
            p.status = YBPropositionStatus.CLOSED
            p.convergence_path = path
            self._persist_locked()
            return True

    def propositions_similar_to(self, fp: YBContextFingerprint, limit: int = 3) -> list[YBOpenProposition]:
        """Recall by SCENARIO SIMILARITY only. Confidence affects ranking, never
        reachability — otherwise decay silently removes a proposition from recall
        before `max_attempts` can abandon it (defect #3: Abandoned was dead code).
        A decaying proposition must stay findable so it can be abandoned explicitly.
        """
        with self._locked():
            self._load_locked()
            hits: list[tuple[YBOpenProposition, float]] = []
            for p in self._items.values():
                if p.status in (YBPropositionStatus.CLOSED, YBPropositionStatus.ABANDONED):
                    continue
                sim = p.fingerprint.similarity_to(fp)
                if sim >= self._threshold:
                    hits.append((p, sim * p.confidence))  # confidence orders, never gates
            hits.sort(key=lambda x: x[1], reverse=True)
            return [p for p, _ in hits[:limit]]

    def abandoned_similar_to(self, fp: YBContextFingerprint, limit: int = 3) -> list[YBOpenProposition]:
        """Return terminal propositions for the same scenario.

        Abandoned is a cross-run decision: recalling it must stop before any
        action executes, otherwise every new run creates a fresh open
        proposition and repeats the work that max_attempts already rejected.
        """
        with self._locked():
            self._load_locked()
            hits: list[tuple[YBOpenProposition, float]] = []
            for p in self._items.values():
                if p.status != YBPropositionStatus.ABANDONED:
                    continue
                sim = p.fingerprint.similarity_to(fp)
                if sim >= self._threshold:
                    hits.append((p, sim * p.confidence))
            hits.sort(key=lambda x: x[1], reverse=True)
            return [p for p, _ in hits[:limit]]

    def find_or_create_open(self, fp: YBContextFingerprint) -> YBOpenProposition:
        """Merge a new failure into a similar OPEN proposition instead of spawning
        a fresh uuid each time. Keeps ONE proposition per problem: feedback and
        attempts accumulate on it, Abandoned becomes reachable, and the store
        stops growing without bound (defect #3 + fragmented feedback).
        """
        with self._locked():
            self._load_locked()
            best: YBOpenProposition | None = None
            best_sim = 0.0
            for p in self._items.values():
                if p.status not in (YBPropositionStatus.OPEN, YBPropositionStatus.CONVERGING):
                    continue
                sim = p.fingerprint.similarity_to(fp)
                if sim >= self._threshold and sim > best_sim:
                    best, best_sim = p, sim
            if best is not None:
                merged = list(dict.fromkeys(
                    best.fingerprint.attempted_actions + fp.attempted_actions
                ))
                best.fingerprint = YBContextFingerprint(
                    best.fingerprint.goal, best.fingerprint.state_snapshot, merged
                )
                best.status = YBPropositionStatus.OPEN
                self._persist_locked()
                return best
            p = YBOpenProposition(identifier=str(uuid.uuid4()), fingerprint=fp)
            self._items[p.identifier] = p
            self._persist_locked()
            return p

    def mark_recalled(self, identifier: str) -> None:
        with self._locked():
            self._load_locked()
            p = self._items.get(identifier)
            if p:
                p.last_recalled_at = datetime.now(timezone.utc).isoformat()
                self._persist_locked()

    def mark_converged(self, identifier: str, path: str) -> None:
        with self._locked():
            self._load_locked()
            p = self._items.get(identifier)
            if p and p.status not in _TERMINAL:
                p.status = YBPropositionStatus.CLOSED
                p.convergence_path = path
                self._persist_locked()

    def mark_abandoned(self, identifier: str, reason: str) -> None:
        with self._locked():
            self._load_locked()
            p = self._items.get(identifier)
            if p and p.status not in _TERMINAL:
                p.status = YBPropositionStatus.ABANDONED
                p.abandon_reason = reason
                self._persist_locked()

    def update(self, p: YBOpenProposition) -> None:
        with self._locked():
            self._load_locked()
            current = self._items.get(p.identifier)
            if current is None:
                self._items[p.identifier] = p
            elif current.status in _TERMINAL:
                return  # A late result cannot reopen or replace the first decision.
            else:
                current._merge_progress(p)
                current.status = p.status
                current.convergence_path = p.convergence_path
                current.abandon_reason = p.abandon_reason
            self._persist_locked()
            p._remember_progress()
