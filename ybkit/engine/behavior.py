from __future__ import annotations

import json
import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from .types import YBActionKind, YBBehaviorStatus, YBDimensionKind
from .state import YBCondition, YBSkillState, _keys_in_expression
from .seeds import _seed_expr, _seed_number, _seed_params, _seed_status, _seed_text
from .skills import YBSkill, YBSkillAction
from .ports import YBActionExecution, YBPerception
from .propositions import YBOpenProposition


# ---------------------------------------------------------------------------
# Dimension hints (seed shape kept as data; behaviors are what get registered)
# ---------------------------------------------------------------------------

@dataclass
class YBDimensionHint:
    kind: YBDimensionKind
    goal_pattern: str
    injected_value: dict[str, Any]
    source_path: str

    @classmethod
    def hint_with(cls, kind: YBDimensionKind, goal: str, value: dict[str, Any], path: str) -> "YBDimensionHint":
        return cls(kind=kind, goal_pattern=goal, injected_value=value, source_path=path)


# ---------------------------------------------------------------------------
# Behavior module: policy + verify + spawn (the meta-rule)
# ---------------------------------------------------------------------------

@dataclass
class YBBehaviorCandidate:
    """One action a behavior proposes, with its reason and confidence.
    `branch` identifies which internal variant proposed it, so convergence can
    promote/reject exactly that branch rather than the whole behavior.
    """
    action: YBSkillAction
    reason: str
    confidence: float
    behavior: "YBBehavior | None" = None
    branch: "YBBehaviorBranch | None" = None


class YBBehavior(ABC):
    """A behavior owns both 'what to do' (policy) and 'how to judge success'
    (verify), plus the meta-rule (spawn) that turns a seed into a child behavior.
    """

    def __init__(self, intent: str, source_path: str = "skill:base") -> None:
        self.intent = intent
        self.source_path = source_path

    @property
    @abstractmethod
    def reads(self) -> set[str]:
        """State keys this behavior depends on (replaces static known_keys)."""

    @abstractmethod
    def policy(self, state: YBSkillState, skill: YBSkill | None,
               prop: "YBOpenProposition | None") -> list[YBBehaviorCandidate]:
        ...

    @abstractmethod
    def verify(self, state: YBSkillState, execution: YBActionExecution,
               perception: YBPerception) -> bool:
        """Judge success. This is a judgment rule, not a postcondition string."""

    @abstractmethod
    def verify_expression(self) -> str:
        """Goal-level success criterion, inherited by spawned children."""

    def spawn(self, seed: dict[str, Any], goal: str | None = None,
              status: str = YBBehaviorStatus.PROVISIONAL) -> "YBSeedBehavior":
        """Meta-rule: compile a structured seed into a child behavior.
        The result is PROVISIONAL by default — a hypothesis, not yet truth.
        Only reality (execution + verify) may promote it to VERIFIED.
        A seed with neither action nor verify criterion is rejected.
        """
        kind = _seed_text(seed, "kind", YBDimensionKind.ENTRY_ALIAS)
        params = _seed_params(seed)
        if "status" in seed:
            # 种子自带的 status 不能自称 verified/rejected（grow_branch 会照用，
            # 这里同样拒绝，免得同一个字段在两条路径上含义不一致）。
            _seed_status(seed)
        # A bare command string is DATA, not a behavior. The seed must carry its
        # own judgment rule; inheriting the base verify would smuggle data in as
        # a behavior and defeat the whole point of the abstraction.
        verify_expr = seed.get("verify_expr")
        if not params or not verify_expr:
            raise ValueError(
                "behavior seed needs BOTH action_params and verify_expr "
                "(a command/procedure alone is data, not a behavior)"
            )
        if not isinstance(verify_expr, str):
            raise ValueError(f"verify_expr must be a string, got {type(verify_expr).__name__}")
        branch = YBBehaviorBranch(
            name=_seed_text(seed, "name", _seed_text(seed, "source_path", f"variant-1")),
            action=YBSkillAction(
                name=_seed_text(seed, "action_name", f"internalized:{kind}"),
                kind=_seed_text(seed, "action_kind", YBActionKind.SHELL),
                params=params,
                pre_condition=YBCondition(_seed_expr(seed, "pre", "true")),
                post_condition=YBCondition(verify_expr),
                timeout=_seed_number(seed, "timeout", 3.0),
                poll_interval=_seed_number(seed, "poll_interval", 0.5),
            ),
            verify_expr=verify_expr,
            env_guard=YBCondition(_seed_expr(seed, "env_guard", "true")),
            status=status,
            source_path=_seed_text(seed, "source_path", f"seed:{kind}"),
        )
        return YBSeedBehavior(
            intent=goal or self.intent,
            source_path=seed.get("source_path", f"seed:{kind}"),
            reads=self.reads | _keys_in_expression(verify_expr) | _keys_in_expression(branch.env_guard.expression),
            branches=[branch],
            status=status,
        )


class YBSkillBehavior(YBBehavior):
    """Initial behavior. It reads a YBSkill (data) and owns the base judgment."""

    def __init__(self, skill: YBSkill) -> None:
        super().__init__(intent=skill.goal or skill.name, source_path="skill:base")
        self._skill = skill
        keys: set[str] = set()
        for a in skill.actions:
            keys |= _keys_in_expression(a.pre_condition.expression)
            keys |= _keys_in_expression(a.post_condition.expression)
        self._reads = keys

    @property
    def reads(self) -> set[str]:
        return set(self._reads)

    def policy(self, state, skill=None, prop=None) -> list[YBBehaviorCandidate]:
        active = skill or self._skill
        conf = 0.60 if prop else 0.55
        return [
            YBBehaviorCandidate(a, f"skill:fallback:{name}", conf, self)
            for name in active.fallback_order
            if (a := active.action_named(name)) is not None
        ]

    def verify(self, state, execution, perception) -> bool:
        expr = self.verify_expression()
        return bool(expr) and YBCondition(expr).evaluate(state)

    def verify_expression(self) -> str:
        # The fallback order is the executable policy; its first action defines
        # the base goal criterion. Do not accidentally verify an action that is
        # not even reachable through the policy.
        for name in self._skill.fallback_order:
            action = self._skill.action_named(name)
            if action is not None and action.post_condition.expression and action.post_condition.expression != "true":
                return action.post_condition.expression
        return ""


@dataclass
class YBBehaviorBranch:
    """One flow variant inside a child behavior.

    A child behavior defines an intent (e.g. "登录 GitHub"); branches are the
    different ways to achieve it under different environments (home PC vs work
    PC) or successive refinements of the same flow. Each branch carries its own
    action + judgment + lifecycle status, so a new environment grows a new branch
    instead of overwriting a working one.
    """
    name: str
    action: YBSkillAction
    verify_expr: str
    env_guard: YBCondition
    status: str = YBBehaviorStatus.PROVISIONAL
    source_path: str = ""

    _CONFIDENCE = {
        YBBehaviorStatus.PROVISIONAL: 0.55,
        YBBehaviorStatus.VERIFIED: 0.88,
        YBBehaviorStatus.REJECTED: 0.25,
    }

    def matches(self, state: YBSkillState, strict: bool = False) -> bool:
        """Is this branch applicable in the current environment?"""
        return self.env_guard.evaluate(state, strict=strict)

    def missing_guard_keys(self, state: YBSkillState) -> set[str]:
        """Environment keys this branch expects but the observation lacks."""
        return self.env_guard.missing_keys(state)

    def confidence(self) -> float:
        return self._CONFIDENCE.get(self.status, 0.55)


class YBSeedBehavior(YBBehavior):
    """Child behavior = a set of flow variants (branches) sharing one intent.

    Compiled from a seed by the behavior module. Synthesized ≠ correct: every
    branch starts PROVISIONAL and only reality (execution + verify) promotes it.
    Next time the same intent appears, policy() selects the matching branch by
    environment; new environments grow a new branch → self-iteration.
    """

    passed_branch: "YBBehaviorBranch | None" = None  # the one branch reality actually verified

    def __init__(self, intent: str, source_path: str, reads: set[str],
                 branches: list[YBBehaviorBranch] | None = None,
                 status: str = YBBehaviorStatus.PROVISIONAL) -> None:
        super().__init__(intent=intent, source_path=source_path)
        self._reads = reads
        self.branches: list[YBBehaviorBranch] = branches or []
        self.status = status
        self.passed_branch = None

    # -- compatibility: the historical single-action view is branch[0] --
    @property
    def action(self) -> YBSkillAction | None:
        return self.branches[0].action if self.branches else None

    @property
    def _verify_expr(self) -> str:
        return self.branches[0].verify_expr if self.branches else "true"

    @property
    def reads(self) -> set[str]:
        return set(self._reads)

    def policy(self, state, skill=None, prop=None) -> list[YBBehaviorCandidate]:
        """Pick the branches applicable in THIS environment, best first.
        No branch matches → empty list → caller grows a new branch for this env.
        """
        out: list[YBBehaviorCandidate] = []
        for br in self.branches:
            if br.matches(state):
                out.append(YBBehaviorCandidate(
                    br.action, f"{br.status}:{self.source_path}/{br.name}",
                    br.confidence(), self, br,
                ))
        out.sort(key=lambda c: c.confidence, reverse=True)
        return out

    def verify(self, state, execution, perception) -> bool:
        """Environment-aware fallback: only branches whose env_guard matches
        THIS state may count. Used when no specific executed branch is given.
        Never lets a home branch's criterion pass a work-environment check.
        """
        return any(YBCondition(br.verify_expr).evaluate(state)
                   for br in self.branches if br.matches(state))

    def verify_branch(self, state, branch: YBBehaviorBranch) -> bool:
        """Judge exactly the branch that was actually executed. This is the
        authoritative check used by reality verification during convergence —
        a branch passes only its OWN criterion, never a sibling's."""
        return YBCondition(branch.verify_expr).evaluate(state)

    def verify_expression(self) -> str:
        return self.branches[0].verify_expr if self.branches else "true"

    def grow_branch(self, seed: dict[str, Any], goal: str | None = None) -> YBBehaviorBranch:
        """Iterate the child behavior: add a new flow variant from a seed.
        Used when an existing intent meets a new environment, or a proven flow
        needs a refinement — the behavior grows instead of being replaced.
        """
        params = _seed_params(seed)
        verify_expr = seed.get("verify_expr") or self.verify_expression()
        if not params or not verify_expr:
            raise ValueError("branch seed needs BOTH action_params and verify_expr")
        if not isinstance(verify_expr, str):
            raise ValueError(f"verify_expr must be a string, got {type(verify_expr).__name__}")
        env_expr = _seed_expr(seed, "env_guard", "true")
        branch_no = len(self.branches) + 1
        br = YBBehaviorBranch(
            name=_seed_text(seed, "name", _seed_text(seed, "source_path", f"variant-{branch_no}")),
            action=YBSkillAction(
                name=_seed_text(seed, "action_name", f"branch:{self.intent}:{branch_no}"),
                kind=_seed_text(seed, "action_kind", YBActionKind.SHELL),
                params=params,
                pre_condition=YBCondition(_seed_expr(seed, "pre", "true")),
                post_condition=YBCondition(verify_expr),
                timeout=_seed_number(seed, "timeout", 3.0),
                poll_interval=_seed_number(seed, "poll_interval", 0.5),
            ),
            verify_expr=verify_expr,
            env_guard=YBCondition(env_expr),
            status=_seed_status(seed),
            source_path=_seed_text(seed, "source_path", f"branch:{self.intent}:{branch_no}"),
        )
        # Content dedup: re-proposing the same variant must not pile up duplicates.
        key = _branch_key(br)
        if any(_branch_key(existing) == key for existing in self.branches):
            return next(b for b in self.branches if _branch_key(b) == key)
        self.branches.append(br)
        self._reads |= _keys_in_expression(env_expr) | _keys_in_expression(verify_expr)
        return br


def _branch_key(br: "YBBehaviorBranch") -> tuple:
    """Content identity of a branch (name excluded — auto-generated, not content).

    Two behaviors sharing (intent, source_path) can still carry different
    variants, so registry merges compare branches by content — re-proposing the
    same variant must not pile up duplicates.  Name is excluded because it is
    auto-generated (variant-N) and not part of the semantic content.
    """
    return (
        json.dumps(br.action.params, sort_keys=True, ensure_ascii=False),
        br.verify_expr,
        br.env_guard.expression,
        br.action.kind,
        br.action.pre_condition.expression,
        br.action.timeout,
        br.action.poll_interval,
    )
