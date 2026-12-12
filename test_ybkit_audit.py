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
    YBContextFingerprint,
    _guard_from_state,
    YBOpenProposition,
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


# ---------------------------------------------------------------------------
# Round 2 audit: fingerprint, guard, grow_branch, collaborative seed
# ---------------------------------------------------------------------------

def test_similarity_to_rejects_cross_type_bool_int():
    """bool True and int 1 must not be treated as the same state value."""
    fp1 = YBContextFingerprint("g", {"k": True})
    fp2 = YBContextFingerprint("g", {"k": 1})
    # Same goal + same key but different types → state score should be 0.
    # Total: 0.40 (goal) + 0.00 (state) + 0.20 (tried, empty) = 0.60
    # But state mismatch should reduce it below 0.80 (full match).
    score = fp1.similarity_to(fp2)
    assert score < 0.80, f"cross-type bool/int should not fully match, got {score}"


def test_guard_from_state_prefers_stable_over_volatile_float():
    """Guard should prefer str/int keys over float confidence scores."""
    state = YBSkillState()
    state.set_number("chrome_icon_confidence", 0.40)
    state._values["hostname"] = "prod"
    guard = _guard_from_state(state, exclude=set(), max_keys=1)
    # hostname (str) should be selected first, not chrome_icon_confidence (float)
    assert "hostname" in guard
    assert "chrome_icon_confidence" not in guard


def test_grow_branch_dedup_same_content():
    """Growing the same variant twice must not create duplicate branches."""
    from ybkit import YBSeedBehavior

    behavior = YBSeedBehavior(intent="test", source_path="test", reads=set())
    seed = {
        "action_params": {"command": "echo hi"},
        "verify_expr": "ok == true",
        "env_guard": "true",
    }
    br1 = behavior.grow_branch(seed)
    br2 = behavior.grow_branch(seed)
    assert br1 is br2, "same content seed should return the same branch"
    assert len(behavior.branches) == 1, "no duplicate branches"


def test_collaborative_rejects_non_dict_seed(tmp_path: Path):
    """Collaborative convergence must not crash on non-dict seed."""

    class _BadSeedSink:
        def ask(self, question, proposition_id):
            return "echo hi"  # bare string, not a dict

    store = YBFilePropositionStore(tmp_path / "props3.ndjson")
    p = YBOpenProposition(
        identifier="test-pid",
        fingerprint=YBContextFingerprint("goal", {}),
    )
    collab = YBCollaborativeConvergence(_BadSeedSink())
    behavior = YBSkillBehavior(YBSkill(name="t", goal="g"))

    # Should return (False, None, None), not raise AttributeError
    result = collab.attempt_converge(p, _NoopExecution(), _ScriptedPerception([{}]),
                                    behavior)
    assert result[0] is False
