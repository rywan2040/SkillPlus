import pytest

import ybkit.engine.convergence as convergence_module
from ybkit.engine.behavior import YBSkillBehavior
from ybkit.engine.convergence import YBAutonomousConvergence
from ybkit.engine.feedback import YBFailureKind
from ybkit.engine.propositions import YBContextFingerprint, YBOpenProposition
from ybkit.engine.registry import YBBehaviorRegistry
from ybkit.engine.skills import YBSkill
from ybkit.engine.state import YBSkillState


class _Perception:
    def __init__(self, state=None, error_at=None):
        self.state = state or YBSkillState()
        self.error_at = error_at
        self.calls = 0

    def observe(self):
        self.calls += 1
        if self.calls == self.error_at:
            return self.state, OSError("AI model observation unavailable")
        return self.state, None


class _Execution:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def execute(self, action, state):
        self.calls.append(dict(action.params))
        return self.result


class _Synthesizer:
    def __init__(self, seeds):
        self.seeds = seeds

    def synthesize(self, proposition, state, behavior, feedback=None):
        return self.seeds


def _proposition():
    return YBOpenProposition("p", YBContextFingerprint("g", {}))


def test_merged_branch_is_executed_once(monkeypatch):
    monkeypatch.setattr(convergence_module.time, "sleep", lambda _seconds: None)
    behavior = YBSkillBehavior(YBSkill(goal="g"))
    seeds = [
        {"action_params": {"x": 1}, "verify_expr": "true", "source_path": "same"},
        {"action_params": {"x": 2}, "verify_expr": "true", "source_path": "same"},
    ]
    execution = _Execution((False, RuntimeError("failed")))
    strategy = YBAutonomousConvergence(
        _Synthesizer(seeds), YBBehaviorRegistry()
    )

    result = strategy.attempt_converge(
        _proposition(), execution, _Perception(), behavior
    )

    assert result == (False, None, None)
    assert execution.calls == [{"x": 1}, {"x": 2}]


def test_ai_model_observation_error_cannot_promote(monkeypatch):
    monkeypatch.setattr(convergence_module.time, "sleep", lambda _seconds: None)
    state = YBSkillState()
    state.set_bool("ready", True)
    behavior = YBSkillBehavior(YBSkill(goal="g"))
    registry = YBBehaviorRegistry()
    execution = _Execution((True, None))
    strategy = YBAutonomousConvergence(
        _Synthesizer([{
            "action_params": {"x": 1},
            "verify_expr": "ready == true",
        }]),
        registry,
    )

    result = strategy.attempt_converge(
        _proposition(), execution, _Perception(state, error_at=3), behavior
    )

    assert result == (False, None, None)
    assert execution.calls == [{"x": 1}]
    assert not registry.behaviors_for_fingerprint(
        YBContextFingerprint("g", {})
    )


def test_invalid_seed_does_not_abort_valid_sibling(monkeypatch):
    monkeypatch.setattr(convergence_module.time, "sleep", lambda _seconds: None)
    behavior = YBSkillBehavior(YBSkill(goal="g"))
    proposition = _proposition()
    execution = _Execution((True, None))
    strategy = YBAutonomousConvergence(_Synthesizer([
        None,
        {"action_params": {"x": 1}, "verify_expr": "true"},
    ]))

    result = strategy.attempt_converge(
        proposition, execution, _Perception(), behavior
    )

    assert result[0] is True
    assert execution.calls == [{"x": 1}]
    assert any(item.failure_kind == YBFailureKind.SEED_REJECTED
               for item in proposition.feedback.items)
