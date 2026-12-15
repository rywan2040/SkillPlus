from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from .seeds import _seed_params


def _record_seed_rejection(p, state, seed: dict[str, Any], note: str) -> None:
    """A rejected seed is information: whoever proposes next must see it was tried."""
    try:
        params = _seed_params(seed) or {}
    except ValueError:
        params = {}
    p.feedback.add(YBFeedbackItem(
        action_params=dict(params),
        verify_expr=str(seed.get("verify_expr") or ""),
        failure_kind=YBFailureKind.SEED_REJECTED,
        source_path=str(seed.get("source_path") or "seed"),
        observation=state.snapshot() if state is not None else {},
        note=note,
    ))


# ---------------------------------------------------------------------------
# Reality feedback — the missing half of "guess + verify"
# ---------------------------------------------------------------------------

class YBFailureKind:
    EXECUTION_FAILED = "execution_failed"      # the action itself could not run
    VERIFY_UNSATISFIED = "verify_unsatisfied"  # it ran, but reality failed the criterion
    SEED_REJECTED = "seed_rejected"            # never ran: the behavior module refused the seed


@dataclass
class YBFeedbackItem:
    """One rejected hypothesis, recorded by reality. A hallucination that was
    put to the test and failed — kept so the next guess does not repeat it."""
    action_params: dict[str, Any]
    verify_expr: str
    failure_kind: str
    source_path: str = ""
    observation: dict[str, Any] = field(default_factory=dict)
    note: str = ""

    def signature(self) -> str:
        """Stable identity of the action, so a guess can be recognized as 'tried'."""
        return json.dumps(self.action_params, sort_keys=True, ensure_ascii=False)

    def command(self) -> str | None:
        return self.action_params.get("command")

    def to_dict(self) -> dict[str, Any]:
        return {
            "actionParams": self.action_params, "verifyExpr": self.verify_expr,
            "failure": self.failure_kind, "source": self.source_path,
            "observation": self.observation, "note": self.note,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "YBFeedbackItem":
        return cls(
            action_params=d.get("actionParams", {}), verify_expr=d.get("verifyExpr", ""),
            failure_kind=d.get("failure", YBFailureKind.VERIFY_UNSATISFIED),
            source_path=d.get("source", ""), observation=d.get("observation", {}),
            note=d.get("note", ""),
        )


class YBSynthesisFeedback:
    """Accumulated reality feedback for one proposition. Passed to the NEXT
    synthesize() so the AI model guesses with direction instead of
    blindly repeating a rejected hypothesis."""

    def __init__(self, items: list[YBFeedbackItem] | None = None) -> None:
        self.items: list[YBFeedbackItem] = list(items or [])

    def add(self, item: YBFeedbackItem) -> None:
        # de-duplicate by action signature: same guess failing twice is one lesson
        if any(i.signature() == item.signature() for i in self.items):
            return
        self.items.append(item)

    def rejected_signatures(self) -> set[str]:
        return {i.signature() for i in self.items}

    def rejected_commands(self) -> list[str]:
        return [c for i in self.items if (c := i.command())]

    def has_tried(self, action_params: dict[str, Any]) -> bool:
        sig = json.dumps(action_params, sort_keys=True, ensure_ascii=False)
        return sig in self.rejected_signatures()

    def last_observation(self) -> dict[str, Any]:
        return self.items[-1].observation if self.items else {}

    def summary(self) -> str:
        """Compact, LLM-readable digest of what reality already ruled out."""
        if not self.items:
            return "（无实证反馈：这是第一次尝试）"
        lines = [f"已有 {len(self.items)} 个假设被驳回，请勿重复："]
        for i in self.items:
            cmd = i.command() or i.signature()
            if i.failure_kind == YBFailureKind.SEED_REJECTED:
                kind = "种子被行为模块拒绝，未执行"
            elif i.failure_kind == YBFailureKind.EXECUTION_FAILED:
                kind = "执行失败"
            else:
                kind = "执行了但未满足判据"
            line = f"  - {cmd}  [{kind}] 判据={i.verify_expr}"
            if i.note:
                line += f"  原因: {i.note}"
            lines.append(line)
        obs = self.last_observation()
        if obs:
            lines.append(f"  最近一次驳回时的观测: {obs}")
        return "\n".join(lines)

    def to_dicts(self) -> list[dict[str, Any]]:
        return [i.to_dict() for i in self.items]

    @classmethod
    def from_dicts(cls, rows: list[dict[str, Any]]) -> "YBSynthesisFeedback":
        return cls([YBFeedbackItem.from_dict(r) for r in rows or []])
