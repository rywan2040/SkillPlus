from unittest.mock import Mock

import pytest

from ybkit.core import (YBBehaviorRegistry, YBCondition, YBFilePropositionStore,
                        YBRunOutcome, YBSkill, YBSkillAction, YBSkillBehavior,
                        YBSkillExecutor, YBSkillState)


@pytest.fixture
def engine(tmp_path):
    sensor, actions, trace = Mock(), Mock(), Mock()
    sensor.observe.return_value = YBSkillState(), None
    actions.execute.return_value = True, None
    registry = YBBehaviorRegistry()
    store = YBFilePropositionStore(tmp_path / "props.ndjson")
    return YBSkillExecutor(sensor, actions, store, registry, None, trace), sensor, actions, registry, trace


def ready():
    state = YBSkillState()
    state.set_bool("ready", True)
    return state


def test_unreachable_condition_cannot_skip_execution(engine):
    ex, sensor, actions, _, _ = engine
    sensor.observe.return_value = ready(), None
    unused = YBSkillAction("unused", post_condition=YBCondition("ready == true"))
    skill = YBSkill("task", "g", [YBSkillAction("run"), unused], ["run"])
    assert ex.run_skill(skill)[0] == YBRunOutcome.SUCCEEDED
    actions.execute.assert_called_once()
    assert actions.execute.call_args.args[0].name == "run"


@pytest.mark.parametrize("initial", [True, False])
def test_partial_observation_cannot_verify(engine, initial):
    ex, sensor, actions, _, trace = engine
    sensor.observe.side_effect = ([] if initial else [(YBSkillState(), None)]) + [
        (ready(), OSError("unavailable"))]
    run = YBSkillAction("run", post_condition=YBCondition("ready == true"))
    outcome, failure, _ = ex.run_skill(YBSkill("task", "g", [run], ["run", "run"]))
    assert outcome == YBRunOutcome.SUSPENDED
    assert failure.type == trace.append.call_args.kwargs["error_type"] == "ObservationFailed"
    assert actions.execute.call_count == (0 if initial else 1)


def test_disabled_convergence_reuses_open_proposition(engine):
    ex, _, _, _, trace = engine
    skill = YBSkill(goal="g")
    first, second = ex.run_skill(skill), ex.run_skill(skill)
    assert first[0] == second[0] == YBRunOutcome.SUSPENDED
    assert first[2] and first[2] == second[2]
    assert trace.append.call_count == 2


def test_recalled_branch_is_verified_individually(engine):
    ex, _, actions, registry, _ = engine
    skill = YBSkill(goal="g")
    child = YBSkillBehavior(skill).spawn({"action_params": {"x": 1}, "verify_expr": "true"})
    sibling = child.grow_branch({"action_params": {"x": 2}, "verify_expr": "true"})
    registry.register_provisional(child)
    registry.reject(child)
    assert ex.run_skill(skill)[0] == YBRunOutcome.SUCCEEDED
    actions.execute.assert_called_once()
    assert child.status == child.branches[0].status == "verified"
    assert sibling.status == "rejected"


def test_long_fallback_chain(engine):
    ex, _, actions, _, trace = engine
    actions.execute.return_value = False, RuntimeError("failed")
    skill = YBSkill("task", "g", [YBSkillAction("run")], ["run"] * 1500)
    assert ex.run_skill(skill)[0] == YBRunOutcome.SUSPENDED
    assert actions.execute.call_count == trace.append.call_args.kwargs["retries"] == 1500
