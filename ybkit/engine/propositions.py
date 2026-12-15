from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from .types import YBPropositionStatus
from .feedback import YBSynthesisFeedback


# ---------------------------------------------------------------------------
# Context fingerprint + similarity
# ---------------------------------------------------------------------------

class YBContextFingerprint:
    def __init__(self, goal: str, state_snapshot: dict[str, Any], attempted_actions: list[str] | None = None) -> None:
        self._goal = goal
        self._snap = dict(state_snapshot)
        self._tried = attempted_actions or []

    @property
    def goal(self) -> str: return self._goal
    @property
    def state_snapshot(self) -> dict[str, Any]: return dict(self._snap)
    @property
    def attempted_actions(self) -> list[str]: return list(self._tried)

    def similarity_to(self, other: "YBContextFingerprint") -> float:
        score = 0.0
        if self._goal == other._goal:
            score += 0.40
        # With no observable state on either side, matching goals are the only
        # shared scenario evidence. Treat two empty snapshots as matching the
        # state component; otherwise a new run's initial fingerprint (no tried
        # actions yet) cannot recall the failed proposition for this goal.
        if self._goal and self._goal == other._goal and not self._snap and not other._snap:
            score += 0.40
        keys = set(self._snap.keys()) & set(other._snap.keys())
        if keys:
            acc = 0.0
            for k in keys:
                a, b = self._snap[k], other._snap[k]
                if isinstance(a, (int, float)) and not isinstance(a, bool) and \
                   isinstance(b, (int, float)) and not isinstance(b, bool):
                    scale = max(1.0, abs(a), abs(b))
                    acc += 1.0 - min(1.0, abs(a - b) / scale)
                elif type(a) is type(b) and a == b:
                    acc += 1.0
                # else: type mismatch — score 0, consistent with _eval_atom
            score += 0.40 * (acc / len(keys))
        sa, sb = set(self._tried), set(other._tried)
        uni = sa | sb
        if uni:
            score += 0.20 * (len(sa & sb) / len(uni))
        return min(1.0, score)


# ---------------------------------------------------------------------------
# Open proposition
# ---------------------------------------------------------------------------

class YBOpenProposition:
    def __init__(self, identifier: str, fingerprint: YBContextFingerprint) -> None:
        self.identifier = identifier
        self.fingerprint = fingerprint
        self.opened_at = datetime.now(timezone.utc).isoformat()
        self.status = YBPropositionStatus.OPEN
        self.convergence_attempts = 0
        self.confidence = 1.0
        self.convergence_path: str | None = None
        self.abandon_reason: str | None = None
        self.last_recalled_at = self.opened_at
        self.feedback = YBSynthesisFeedback()  # reality's verdicts travel with the proposition
        self.stagnation_count = 0  # consecutive rounds with NO new hypothesis tried
        self.collaboration_attempts = 0  # rounds that already asked a human
        self._remember_progress()

    def _remember_progress(self) -> None:
        # Local read baseline only. The on-disk format remains unchanged.
        self._progress = (self.convergence_attempts, self.collaboration_attempts,
                          self.stagnation_count, self.confidence)

    def _merge_progress(self, incoming: "YBOpenProposition") -> None:
        """Apply only the work performed since the caller read its snapshot."""
        attempts, collab, stagnant, confidence = incoming._progress
        self.convergence_attempts += max(0, incoming.convergence_attempts - attempts)
        self.collaboration_attempts += max(0, incoming.collaboration_attempts - collab)
        if incoming.confidence != confidence:
            if self.confidence == confidence or not confidence:
                self.confidence = incoming.confidence
            else:
                self.confidence *= incoming.confidence / confidence
        previous = len(self.feedback.items)
        for item in incoming.feedback.items:
            self.feedback.add(item)
        if len(self.feedback.items) > previous or incoming.stagnation_count < stagnant:
            self.stagnation_count = 0
        else:
            self.stagnation_count += incoming.stagnation_count - stagnant
        tried = dict.fromkeys(self.fingerprint.attempted_actions + incoming.fingerprint.attempted_actions)
        self.fingerprint = YBContextFingerprint(self.fingerprint.goal, self.fingerprint.state_snapshot, list(tried))
        self.last_recalled_at = max(self.last_recalled_at, incoming.last_recalled_at)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.identifier,
            "goal": self.fingerprint.goal,
            "state": self.fingerprint.state_snapshot,
            "tried": self.fingerprint.attempted_actions,
            "status": self.status,
            "attempts": self.convergence_attempts,
            "confidence": self.confidence,
            "path": self.convergence_path or "",
            "abandon": self.abandon_reason or "",
            "openedAt": self.opened_at,
            "recalledAt": self.last_recalled_at,
            "feedback": self.feedback.to_dicts(),
            "stagnation": self.stagnation_count,
            "collab": self.collaboration_attempts,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "YBOpenProposition":
        fp = YBContextFingerprint(
            goal=d.get("goal", ""),
            state_snapshot=d.get("state", {}),
            attempted_actions=d.get("tried", []),
        )
        p = cls(identifier=d.get("id", str(uuid.uuid4())), fingerprint=fp)
        p.opened_at = d.get("openedAt", p.opened_at)
        p.status = d.get("status", YBPropositionStatus.OPEN)
        p.convergence_attempts = d.get("attempts", 0)
        p.confidence = d.get("confidence", 1.0)
        p.convergence_path = d.get("path") or None
        p.abandon_reason = d.get("abandon") or None
        p.last_recalled_at = d.get("recalledAt", p.opened_at)
        p.feedback = YBSynthesisFeedback.from_dicts(d.get("feedback", []))
        p.stagnation_count = d.get("stagnation", 0)
        p.collaboration_attempts = d.get("collab", 0)
        p._remember_progress()
        return p
