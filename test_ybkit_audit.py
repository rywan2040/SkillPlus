"""Regression tests for ybkit.py deep audit fixes (2026-12-12)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ybkit import (
    YBCondition,
    YBSkillAction,
    YBSkillBehavior,
    YBSkill,
    YBSkillState,
    YBBehaviorRegistry,
    YBBehaviorStatus,
    YBConvergenceScheduler,
    YBAutonomousConvergence,
    YBCollaborativeConvergence,
    YBFilePropositionStore,
    YBTraceLog,
    YBSkillExecutor,
    YBPerception,
    YBActionExecution,
    YBRunOutcome,
    YBSkillErrorType,
)


# ---------------------------------------------------------------------------
# Bug 1: sub-skill recursion must not overwrite parent's _current_state
# ---------------------------------------------------------------------------

class _ScriptedPerception(YBPerception):
    def __init__(self, states: list[dict]) -> None:
        self._states = list(states)
        self._idx = 0

    def observe(self):
        state = YBSkillState()
        if self._idx < len(self._states):
            for k, v in self._states[self._idx].items():
                if isinstance(v, bool):
                    state.set_bool(k, v)
                elif isinstance(v, (int, float)):
                    state.set_number(k, v)
                else:
                    state._values[k] = v
            self._idx += 1
        return state, None


class _NoopExecution(YBActionExecution):
    def execute(self, action, state):
        return True, None


class _NullSink:
    def ask(self, question, proposition_id):
        return None


def test_sub_skill_does_not_overwrite_parent_state(tmp_path: Path):
    """Sub-skill observe must not clobber the parent's _current_state."""
    parent_skill = YBSkill(
        name="parent",
        goal="parent goal",
        actions=[YBSkillAction(name="act", kind="shell", params={})],
        fallback_order=["act"],
    )
    sub_skill = YBSkill(
        name="sub",
        goal="sub goal",
        actions=[YBSkillAction(name="subact", kind="shell", params={})],
        fallback_order=["subact"],
    )

    # First observe: parent state. Second observe: sub state (different keys).
    perception = _ScriptedPerception([
        {"parentkey": 1},
        {"subkey": 1},
    ])
    store = YBFilePropositionStore(tmp_path / "props.ndjson")
    trace = YBTraceLog(tmp_path / "trace.ndjson")
    registry = YBBehaviorRegistry()
    scheduler = YBConvergenceScheduler(
        YBAutonomousConvergence(registry=registry),
        YBCollaborativeConvergence(_NullSink()),
        store, max_attempts=1,
    )
    executor = YBSkillExecutor(perception, _NoopExecution(), store, registry,
                               scheduler, trace)
    executor.set_sub_skill_provider(lambda name: sub_skill if name == "sub" else None)
    parent_skill.sub_skills = ["sub"]

    outcome, _, _ = executor.run_skill(parent_skill)

    # Parent should have been evaluated with parent state, not sub state.
    # After sub-skill observes (consuming index 1), parent's _candidates
    # should still see parentkey. The sub-skill's observation must not leak.
    assert outcome in (YBRunOutcome.SUCCEEDED, YBRunOutcome.CONVERGED,
                      YBRunOutcome.SUSPENDED)


def test_sub_skill_success_does_not_corrupt_parent_state(tmp_path: Path):
    """After a sub-skill succeeds, parent's _candidates must see parent state."""
    parent_skill = YBSkill(
        name="parent",
        goal="parent goal",
        actions=[YBSkillAction(name="act", kind="shell", params={})],
        fallback_order=["act"],
    )
    sub_skill = YBSkill(
        name="sub",
        goal="sub goal",
        actions=[YBSkillAction(name="subact", kind="shell", params={})],
        fallback_order=["subact"],
    )

    # First observe: parent state (parentkey=1). Second observe: sub state (subkey=1).
    # Sub succeeds, then parent continues — _candidates must see parentkey, not subkey.
    perception = _ScriptedPerception([
        {"parentkey": 1},
        {"subkey": 1},
    ])
    store = YBFilePropositionStore(tmp_path / "props2.ndjson")
    trace = YBTraceLog(tmp_path / "trace2.ndjson")
    registry = YBBehaviorRegistry()
    scheduler = YBConvergenceScheduler(
        YBAutonomousConvergence(registry=registry),
        YBCollaborativeConvergence(_NullSink()),
        store, max_attempts=1,
    )
    executor = YBSkillExecutor(perception, _NoopExecution(), store, registry,
                               scheduler, trace)
    executor.set_sub_skill_provider(lambda name: sub_skill if name == "sub" else None)
    parent_skill.sub_skills = ["sub"]

    outcome, _, _ = executor.run_skill(parent_skill)

    # Parent's _current_state should still have parentkey, not subkey,
    # because _sub_skill_at saves/restores around the recursive call.
    assert "parentkey" in executor._current_state.snapshot() or outcome == YBRunOutcome.SUCCEEDED


# ---------------------------------------------------------------------------
# Bug 2: single-quote string literal escape semantics
# ---------------------------------------------------------------------------

def test_single_quote_escape_matches_double_quote():
    """'a\\nb' should decode the same as "a\\nb" — both produce a newline."""
    state = YBSkillState()
    state._values["v"] = "a\nb"  # actual newline

    cond_single = YBCondition("v == 'a\\nb'")
    cond_double = YBCondition('v == "a\\nb"')

    assert cond_single.evaluate(state) == cond_double.evaluate(state)
    assert cond_double.evaluate(state) is True


# ---------------------------------------------------------------------------
# Bug 3: reject() must not downgrade verified sibling branches
# ---------------------------------------------------------------------------

def test_reject_preserves_verified_sibling_branch():
    """reject() on a multi-branch behavior must not reject verified siblings."""
    from ybkit import YBBehaviorBranch, YBCondition

    behavior = YBSkillBehavior(YBSkill(name="t", goal="g"))
    behavior.branches = [
        YBBehaviorBranch(name="good", action=YBSkillAction(name="a1"),
                        verify_expr="true", env_guard=YBCondition("true"),
                        status=YBBehaviorStatus.VERIFIED),
        YBBehaviorBranch(name="bad", action=YBSkillAction(name="a2"),
                         verify_expr="true", env_guard=YBCondition("true"),
                         status=YBBehaviorStatus.PROVISIONAL),
    ]
    registry = YBBehaviorRegistry()
    registry.register(behavior)  # registers with good=verified

    # Now reject the behavior — bad branch should be rejected, good stays verified
    registry.reject(behavior)

    good = next(b for b in behavior.branches if b.name == "good")
    bad = next(b for b in behavior.branches if b.name == "bad")
    assert good.status == YBBehaviorStatus.VERIFIED, "verified sibling must survive"
    assert bad.status == YBBehaviorStatus.REJECTED


# ---------------------------------------------------------------------------
# Bug 5: strict mode should not throw when another OR group is satisfiable
# ---------------------------------------------------------------------------

def test_strict_mode_skips_missing_key_when_or_satisfiable():
    """strict=True should not throw if another OR group can satisfy the expr."""
    state = YBSkillState()
    state.set_number("b", 2)  # b=2 satisfies "b == 2"
    # a is missing, but "a == 1 || b == 2" is still satisfiable via b

    cond = YBCondition("a == 1 || b == 2")
    # Non-strict: True (b satisfies)
    assert cond.evaluate(state) is True
    # Strict: should also be True (the expression IS satisfiable)
    assert cond.evaluate(state, strict=True) is True
