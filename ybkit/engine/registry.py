from __future__ import annotations

import json
import threading
from functools import wraps
from pathlib import Path
from typing import Any

from .types import YBActionKind, YBBehaviorStatus
from .state import YBCondition
from .skills import YBSkill, YBSkillAction
from .propositions import YBContextFingerprint
from .storage import _atomic_write_lines, _file_lock
from .behavior import (
    YBBehavior, YBBehaviorBranch, YBDimensionHint, YBSeedBehavior, YBSkillBehavior,
    _branch_key,
)


def _branch_to_dict(br: "YBBehaviorBranch") -> dict[str, Any]:
    return {
        "name": br.name,
        "action": br.action.to_dict(),
        "verify_expr": br.verify_expr,
        "env_guard": br.env_guard.expression,
        "status": br.status,
        "source_path": br.source_path,
    }


def _branch_from_dict(d: dict[str, Any]) -> "YBBehaviorBranch":
    return YBBehaviorBranch(
        name=d["name"],
        action=YBSkillAction.from_dict(d["action"]),
        verify_expr=d["verify_expr"],
        env_guard=YBCondition(d.get("env_guard", "true")),
        status=d.get("status", YBBehaviorStatus.PROVISIONAL),
        source_path=d.get("source_path", ""),
    )


def _behavior_to_dict(b: YBBehavior) -> dict[str, Any]:
    """Serialize a registered behavior.

    Only the two behavior shapes this framework produces are persistable; a
    custom YBBehavior subclass carrying arbitrary runtime state is rejected
    loudly rather than silently dropped on the next restart.
    """
    if isinstance(b, YBSeedBehavior):
        return {
            "type": "seed",
            "intent": b.intent,
            "source_path": b.source_path,
            "reads": sorted(b.reads),
            "status": b.status,
            "branches": [_branch_to_dict(br) for br in b.branches],
        }
    if isinstance(b, YBSkillBehavior):
        return {
            "type": "skill",
            "intent": b.intent,
            "source_path": b.source_path,
            "status": getattr(b, "status", YBBehaviorStatus.PROVISIONAL),
            "skill": b._skill.to_dict(),
        }
    raise TypeError(
        f"behavior {type(b).__name__} cannot be persisted; "
        "only YBSeedBehavior and YBSkillBehavior are supported"
    )


def _behavior_from_dict(d: dict[str, Any]) -> YBBehavior:
    kind = d.get("type")
    if kind == "seed":
        return YBSeedBehavior(
            intent=d["intent"],
            source_path=d.get("source_path", ""),
            reads=set(d.get("reads", [])),
            branches=[_branch_from_dict(x) for x in d.get("branches", [])],
            status=d.get("status", YBBehaviorStatus.PROVISIONAL),
        )
    if kind == "skill":
        behavior = YBSkillBehavior(YBSkill.from_dict(d["skill"]))
        # Legacy records did not distinguish verified from rejected skills.
        behavior.status = d.get("status", YBBehaviorStatus.PROVISIONAL)
        return behavior
    raise ValueError(f"unknown behavior record type: {kind!r}")


def _transaction(method):
    """Serialize mutations and roll back live references if the write fails."""
    @wraps(method)
    def change(self, *args, **kwargs):
        with self._thread_lock:
            if self._url is None:
                return method(self, *args, **kwargs)
            # A new or merged incoming object is not part of the last commit.
            behavior = args[0] if args else kwargs.get("behavior")
            status = getattr(behavior, "status", None)
            branches = [(br, br.status) for br in getattr(behavior, "branches", [])]
            try:
                return method(self, *args, **kwargs)
            except Exception:
                if behavior is not None:
                    if status is None:
                        vars(behavior).pop("status", None)
                    else:
                        behavior.status = status
                    for br, old in branches:
                        br.status = old
                self._rollback()
                raise
    return change


class YBBehaviorRegistry:
    """Stores BEHAVIORS (policy + verify) with a lifecycle status, not commands.

    - provisional: co-synthesized by LLM + behavior module, not yet confirmed
    - verified:    reality executed + verify() passed, safe to reuse at high confidence
    - rejected:    failed verification, decayed, revived only on similar recall

    Pass `url` to keep internalized behaviors across restarts. Unlike the
    proposition store this registry does NOT reload before mutating: callers
    hold live behavior objects and mutate them in place (grow_branch,
    passed_branch), so replacing the in-memory list would detach them. Writes
    are atomic and lock-serialized, but two processes over the same file are
    last-writer-wins — one process owns the registry at a time.
    """

    def __init__(self, url: str | Path | None = None) -> None:
        self._behaviors: list[YBBehavior] = []
        self._unreadable: list[str] = []
        self._committed: list[tuple[YBBehavior, list[YBBehaviorBranch], str]] = []
        self._url = Path(url) if url is not None else None
        self._thread_lock = threading.RLock()
        if self._url is not None:
            with _file_lock(self._url, self._thread_lock):
                self._load_locked()

    def _load_locked(self) -> None:
        loaded: list[YBBehavior] = []
        if self._url is not None and self._url.exists():
            # NDJSON records are separated only by LF; Unicode line and
            # paragraph separators can legally occur inside serialized values.
            for line in self._url.read_text(encoding="utf-8").split("\n"):
                if not line.strip():
                    continue
                try:
                    loaded.append(_behavior_from_dict(json.loads(line)))
                except (AttributeError, KeyError, TypeError, ValueError):
                    self._unreadable.append(line)
        if self._unreadable:
            print(f"[Behavior registry] {len(self._unreadable)} 条记录无法解析，已保留: {self._url}")
        self._behaviors = loaded
        self._committed = self._snapshot()

    def _snapshot(self) -> list[tuple[YBBehavior, list[YBBehaviorBranch], str]]:
        # Keep the original references alongside immutable serialized values.
        return [(b, list(getattr(b, "branches", [])),
                 json.dumps(_behavior_to_dict(b), ensure_ascii=False)) for b in self._behaviors]

    def _rollback(self) -> None:
        self._behaviors.clear()
        for behavior, branches, line in self._committed:
            restored = _behavior_from_dict(json.loads(line))
            if isinstance(restored, YBSeedBehavior):
                for branch, saved in zip(branches, restored.branches):
                    vars(branch).update(vars(saved))
                behavior.branches[:] = branches
                restored.branches = behavior.branches
            vars(behavior).update(vars(restored))
            self._behaviors.append(behavior)

    def _ensure_persistable(self, behavior: YBBehavior) -> None:
        """Fail BEFORE mutating: a behavior that cannot be serialized must never
        leave memory ahead of disk."""
        if self._url is None:
            return
        json.dumps(_behavior_to_dict(behavior), ensure_ascii=False)

    def _persist(self) -> None:
        if self._url is None:
            return
        with _file_lock(self._url, self._thread_lock):
            snapshot = self._snapshot()
            lines = [line for _, _, line in snapshot]
            _atomic_write_lines(self._url, lines + self._unreadable)
            self._committed = snapshot

    @_transaction
    def save(self) -> None:
        """Persist behaviors a caller mutated in place (e.g. grow_branch)."""
        self._persist()

    @staticmethod
    def _matches(fp: YBContextFingerprint, b: YBBehavior) -> bool:
        intent = b.intent
        if not intent:
            return False  # an empty intent would prefix-match every goal
        return fp.goal == intent or fp.goal.startswith(intent)

    def behaviors_for_fingerprint(
        self, fp: YBContextFingerprint,
        statuses: set[str] | None = None,
    ) -> list[YBBehavior]:
        if statuses is None:
            statuses = {YBBehaviorStatus.VERIFIED}
        return [b for b in self._behaviors if self._matches(fp, b) and getattr(b, "status", None) in statuses]

    def provisional_for_fingerprint(self, fp: YBContextFingerprint) -> list[YBBehavior]:
        """Provisional/rejected hypotheses awaiting (re)verification."""
        return self.behaviors_for_fingerprint(
            fp, {YBBehaviorStatus.PROVISIONAL, YBBehaviorStatus.REJECTED}
        )

    @staticmethod
    def _merge_branches(target: YBBehavior, source: YBBehavior) -> dict[int, "YBBehaviorBranch"]:
        """Fold source's branches into target, de-duplicated by content.

        Returns a map from source branch id to the canonical branch now living
        on target, so a branch reality just verified can be promoted on the
        registered instance instead of being dropped with the source object.
        """
        if not hasattr(target, "branches"):
            return {}
        mapping: dict[int, "YBBehaviorBranch"] = {}
        for br in getattr(source, "branches", []):
            key = _branch_key(br)
            canonical = next((x for x in target.branches if _branch_key(x) == key), None)
            if canonical is None:
                target.branches.append(br)
                canonical = br
            mapping[id(br)] = canonical
        return mapping

    @_transaction
    def register(self, behavior: YBBehavior) -> None:
        """Register a behavior AFTER reality passed — synthesis alone never verifies.

        Only the branch reality actually verified (`behavior.passed_branch`) is
        promoted. Sibling branches keep their status: a `rejected` branch stays
        rejected and can still be recalled later.

        When a behavior with the same (intent, source_path) is already
        registered, the new object's branches are folded into it first —
        otherwise the branch that just passed reality would be dropped together
        with the object carrying it.
        """
        self._ensure_persistable(behavior)
        sig = (behavior.intent, behavior.source_path)
        target: YBBehavior | None = None
        for b in self._behaviors:
            if (b.intent, b.source_path) == sig:
                target = b
                break
        if target is None:
            self._behaviors.append(behavior)
            target = behavior
            mapping: dict[int, "YBBehaviorBranch"] = {}
        else:
            mapping = self._merge_branches(target, behavior)

        # The object that just passed reality wins over whatever the registered
        # instance remembers from an earlier round.
        passed = getattr(behavior, "passed_branch", None)
        if passed is not None:
            passed = mapping.get(id(passed), passed)
        try:
            if passed is not None:
                # Promote only the verified branch; leave rejected siblings alone.
                passed.status = YBBehaviorStatus.VERIFIED
                if hasattr(target, "branches") and any(
                    br.status == YBBehaviorStatus.VERIFIED for br in target.branches
                ):
                    target.status = YBBehaviorStatus.VERIFIED
                print(f"[Behavior verified] intent={target.intent} path={target.source_path} "
                      f"branch={passed.name} (only verified branch promoted)")
            elif not getattr(target, "branches", None):
                # Legacy single-action behavior with no branch structure.
                target.status = YBBehaviorStatus.VERIFIED
                print(f"[Behavior verified] intent={target.intent} path={target.source_path} "
                      f"(legacy single action)")
            else:
                print(f"[Behavior registered] intent={target.intent} path={target.source_path} "
                      f"— no branch marked passed, nothing promoted")
        finally:
            # One-shot credential: a stale passed_branch must not promote
            # anything in a later round.
            for obj in (behavior, target):
                if hasattr(obj, "passed_branch"):
                    obj.passed_branch = None
        self._persist()

    @_transaction
    def promote_branch(self, behavior: YBBehavior, branch: "YBBehaviorBranch") -> None:
        """Promote exactly one flow variant after it passed reality."""
        self._ensure_persistable(behavior)
        branch.status = YBBehaviorStatus.VERIFIED
        behavior.status = YBBehaviorStatus.VERIFIED
        print(f"[Branch verified] intent={behavior.intent} branch={branch.name} "
              f"env_guard={branch.env_guard.expression}")
        self._persist()

    @_transaction
    def reject_branch(self, behavior: YBBehavior, branch: "YBBehaviorBranch") -> None:
        """Decay exactly one failed variant. The behavior stays verified if any
        other branch is verified; otherwise it decays too and waits for recall.
        """
        self._ensure_persistable(behavior)
        branch.status = YBBehaviorStatus.REJECTED
        branches = getattr(behavior, "branches", [])
        if branches and not any(br.status == YBBehaviorStatus.VERIFIED for br in branches):
            behavior.status = YBBehaviorStatus.REJECTED
        print(f"[Branch rejected] intent={behavior.intent} branch={branch.name} "
              f"(decayed, waits for recall)")
        self._persist()

    @_transaction
    def register_provisional(self, behavior: YBBehavior) -> None:
        """Record a freshly co-synthesized hypothesis; NOT yet trusted."""
        self._ensure_persistable(behavior)
        sig = (behavior.intent, behavior.source_path)
        for b in self._behaviors:
            if (b.intent, b.source_path) == sig:
                # Keep the registered instance's status, but adopt any variant it
                # does not carry yet — otherwise the branch about to be tested
                # (and possibly rejected) would never reach the registry.
                self._merge_branches(b, behavior)
                self._persist()
                return
        self._behaviors.append(behavior)
        self._log(behavior, "provisional (awaiting reality)")
        self._persist()

    @_transaction
    def reject(self, behavior: YBBehavior) -> None:
        self._ensure_persistable(behavior)
        sig = (behavior.intent, behavior.source_path)
        for b in self._behaviors:
            if (b.intent, b.source_path) == sig:
                # Decay only non-verified branches; verified siblings survive.
                for br in getattr(b, "branches", []):
                    if br.status != YBBehaviorStatus.VERIFIED:
                        br.status = YBBehaviorStatus.REJECTED
                if not any(br.status == YBBehaviorStatus.VERIFIED
                           for br in getattr(b, "branches", [])):
                    b.status = YBBehaviorStatus.REJECTED
                self._log(b, "rejected (decayed, waits for recall)")
                self._persist()
                return
        # Unregistered behavior: reject all branches.
        behavior.status = YBBehaviorStatus.REJECTED
        for br in getattr(behavior, "branches", []):
            br.status = YBBehaviorStatus.REJECTED
        self._behaviors.append(behavior)
        self._log(behavior, "rejected (decayed, waits for recall)")
        self._persist()

    def _log(self, b: YBBehavior, tag: str) -> None:
        action = getattr(b, "action", None)
        print(f"[Behavior {tag}] intent={b.intent} path={b.source_path} "
              f"action={action.params if action else '-'}")

    def all_with_status(self) -> list[dict[str, Any]]:
        return [{"intent": b.intent, "source": b.source_path,
                 "status": getattr(b, "status", YBBehaviorStatus.VERIFIED)}
                for b in self._behaviors]

    def behaviors(self) -> list[YBBehavior]:
        """Live behavior objects, for inspection and for callers that must
        mutate a registered behavior in place."""
        return list(self._behaviors)

    # Backward-compatible name used by earlier demos.
    def register_hint(self, hint: YBDimensionHint) -> None:
        br = YBBehaviorBranch(
            name=hint.source_path,
            action=YBSkillAction(
                name=f"internalized:{hint.kind}",
                kind=YBActionKind.SHELL,
                params=hint.injected_value,
                post_condition=YBCondition("true"),
            ),
            verify_expr="true",
            env_guard=YBCondition("true"),
            source_path=hint.source_path,
        )
        child = YBSeedBehavior(
            intent=hint.goal_pattern,
            source_path=hint.source_path,
            reads=set(hint.injected_value.keys()),
            branches=[br],
        )
        self.register(child)


# Compatibility alias for older imports.
YBDimensionRegistry = YBBehaviorRegistry
