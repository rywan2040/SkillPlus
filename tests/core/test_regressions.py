"""Regression tests for defects found during the SkillPlus code review."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from ybkit import (
    YBActionExecution,
    YBAutonomousConvergence,
    YBClarificationSink,
    YBCollaborativeConvergence,
    YBConvergenceScheduler,
    YBContextFingerprint,
    YBFilePropositionStore,
    YBOpenProposition,
    YBPerception,
    YBBehaviorRegistry,
    YBSkill,
    YBSkillAction,
    YBSkillBehavior,
    YBSkillExecutor,
    YBSkillLoader,
    YBSkillState,
    YBTraceLog,
    YBCondition,
)


class _Sink(YBClarificationSink):
    def ask(self, question: str, proposition_id: str):
        return None


def _executor(tmp_path: Path, perception: YBPerception, execution: YBActionExecution):
    store = YBFilePropositionStore(tmp_path / "propositions.ndjson")
    registry = YBBehaviorRegistry()
    trace = YBTraceLog(tmp_path / "trace.ndjson")
    scheduler = YBConvergenceScheduler(
        YBAutonomousConvergence(),
        YBCollaborativeConvergence(_Sink()),
        store,
        max_attempts=3,
    )
    return YBSkillExecutor(perception, execution, store, registry, scheduler, trace), store


def test_condition_rejects_json_boolean_and_preserves_string_false():
    """A JSON boolean must be rejected, not coerced to the default ``true``."""
    with pytest.raises(TypeError):
        YBCondition(False)
    with pytest.raises(TypeError):
        YBCondition(True)

    assert YBCondition("false").evaluate(YBSkillState()) is False
    assert YBCondition("true").evaluate(YBSkillState()) is True


@pytest.mark.parametrize("literal", [False, True, None])
def test_skill_loader_rejects_non_string_pre_and_post_conditions(literal):
    payload = {
        "name": "typed-conditions",
        "actions": [{
            "name": "action",
            "pre": literal,
            "post": "true",
        }],
        "fallback_order": ["action"],
    }
    skill, error = YBSkillLoader().load_from_json(json.dumps(payload))
    assert skill is None
    assert error and "pre" in error

    payload["actions"][0]["pre"] = "true"
    payload["actions"][0]["post"] = literal
    skill, error = YBSkillLoader().load_from_json(json.dumps(payload))
    assert skill is None
    assert error and "post" in error


def test_autonomous_convergence_does_not_execute_false_precondition():
    state = YBSkillState()
    calls: list[str] = []

    class Perception(YBPerception):
        def observe(self):
            return state, None

    class Execution(YBActionExecution):
        def execute(self, action, state):
            calls.append(action.name)
            return True, None

    action = YBSkillAction(
        name="blocked",
        pre_condition=YBCondition("false"),
    )
    skill = YBSkill(name="s", goal="goal", actions=[action], fallback_order=["blocked"])
    proposition = YBOpenProposition(
        identifier="pre-auto",
        fingerprint=YBContextFingerprint("goal", state.snapshot()),
    )

    result = YBAutonomousConvergence().attempt_converge(
        proposition, Execution(), Perception(), YBSkillBehavior(skill), None,
    )

    assert result[0] is False
    assert calls == []


def test_collaborative_convergence_does_not_execute_false_precondition():
    state = YBSkillState()
    calls: list[str] = []

    class Sink(YBClarificationSink):
        def ask(self, question, proposition_id):
            return {
                "action_params": {"command": "blocked"},
                "verify_expr": "true",
                "pre": "false",
            }

    class Perception(YBPerception):
        def observe(self):
            return state, None

    class Execution(YBActionExecution):
        def execute(self, action, state):
            calls.append(action.name)
            return True, None

    proposition = YBOpenProposition(
        identifier="pre-collab",
        fingerprint=YBContextFingerprint("goal", state.snapshot()),
    )
    behavior = YBSkillBehavior(YBSkill(name="s", goal="goal"))

    result = YBCollaborativeConvergence(Sink()).attempt_converge(
        proposition, Execution(), Perception(), behavior,
    )

    assert result[0] is False
    assert calls == []


def test_convergence_verifies_the_executed_action_postcondition():
    skill = YBSkill(name="multi", goal="goal")
    skill.actions = [
        YBSkillAction(name="A", params={}, post_condition=YBCondition("a_ok == true")),
        YBSkillAction(name="B", params={}, post_condition=YBCondition("b_ok == true")),
    ]
    skill.fallback_order = ["B"]

    state = YBSkillState()
    state.set_bool("a_ok", True)
    state.set_bool("b_ok", False)

    class Perception(YBPerception):
        def observe(self):
            return state, None

    calls: list[str] = []

    class Execution(YBActionExecution):
        def execute(self, action, state):
            calls.append(action.name)
            return True, None

    proposition = YBOpenProposition(
        identifier="p",
        fingerprint=YBContextFingerprint("goal", state.snapshot(), []),
    )
    converged, path, _child = YBAutonomousConvergence().attempt_converge(
        proposition, Execution(), Perception(), YBSkillBehavior(skill), None
    )

    assert calls == ["B"]
    assert converged is False
    assert path is None


@pytest.mark.parametrize("provider", [None, lambda name: None])
def test_unresolved_child_blocks_parent(tmp_path, provider):
    class Perception(YBPerception):
        def observe(self):
            return YBSkillState(), None

    class Execution(YBActionExecution):
        def execute(self, action, state):
            pytest.fail("parent must not run")

    skill = YBSkill(name="parent", goal="goal")
    skill.sub_skills = ["missing"]
    skill.actions = [YBSkillAction(name="a", params={}, post_condition=YBCondition("false"))]
    skill.fallback_order = ["a"]
    executor, _ = _executor(tmp_path, Perception(), Execution())
    if provider is not None:
        executor.set_sub_skill_provider(provider)
    with pytest.raises(ValueError, match="missing"):
        executor.run_skill(skill)


def test_empty_state_reuses_failure_until_abandoned(tmp_path):
    calls = []

    class Perception(YBPerception):
        def observe(self):
            return YBSkillState(), None

    class Execution(YBActionExecution):
        def execute(self, action, state):
            calls.append(action.name)
            return False, RuntimeError("failed")

    skill = YBSkill(name="s", goal="goal")
    skill.actions = [YBSkillAction(name="a", params={}, post_condition=YBCondition("false"))]
    skill.fallback_order = ["a"]
    executor, store = _executor(tmp_path, Perception(), Execution())
    _, _, pid = executor.run_skill(skill)
    assert pid and calls
    other = store.find_or_create_open(YBContextFingerprint("other", {}, ["a"]))
    assert other.identifier != pid
    for _ in range(5):
        outcome, _, recalled = executor.run_skill(skill)
        assert recalled == pid
        if outcome == "Abandoned":
            break
    assert outcome == "Abandoned"
    before = len(calls)
    assert executor.run_skill(skill) == ("Abandoned", None, pid)
    assert len(calls) == before


def test_abandoned_proposition_is_not_recreated_or_executed_again(tmp_path: Path):
    state = YBSkillState()
    state.set_bool("ok", False)

    class Perception(YBPerception):
        def observe(self):
            return state, None

    calls: list[str] = []

    class Execution(YBActionExecution):
        def execute(self, action, state):
            calls.append(action.name)
            return True, None

    skill = YBSkill(name="s", goal="goal")
    skill.actions = [YBSkillAction(name="a", params={}, post_condition=YBCondition("ok == true"))]
    skill.fallback_order = ["a"]

    executor, store = _executor(tmp_path, Perception(), Execution())
    fingerprint = YBContextFingerprint("goal", state.snapshot(), [])
    proposition = store.find_or_create_open(fingerprint)
    store.mark_abandoned(proposition.identifier, "test")

    outcome, _failure, proposition_id = executor.run_skill(skill)

    assert outcome == "Abandoned"
    assert proposition_id == proposition.identifier
    assert calls == []
    assert len(store.snapshot()) == 1


@pytest.mark.parametrize(
    "payload",
    [
        {"name": "s", "actions": None},
        {"name": "s", "fallback_order": None},
        {"name": "s", "sub_skills": None},
        {"name": "s", "actions": {}},
        {"name": 7, "goal": [], "actions": []},
    ],
)
def test_loader_rejects_wrong_json_types_without_raising(payload):
    skill, error = YBSkillLoader().load_from_json(json.dumps(payload))
    assert skill is None
    assert error


def test_sub_skill_failure_propagates_to_parent(tmp_path: Path):
    state = YBSkillState()
    state.set_bool("child_ok", False)
    state.set_bool("parent_ok", False)

    class Perception(YBPerception):
        def observe(self):
            return state, None

    calls: list[str] = []

    class Execution(YBActionExecution):
        def execute(self, action, state):
            calls.append(action.name)
            return True, None

    child = YBSkill(name="child", goal="child")
    child.actions = [YBSkillAction(name="child_action", params={}, post_condition=YBCondition("child_ok == true"))]
    child.fallback_order = ["child_action"]

    parent = YBSkill(name="parent", goal="parent", sub_skills=["child"])
    parent.actions = [YBSkillAction(name="parent_action", params={}, post_condition=YBCondition("parent_ok == true"))]
    parent.fallback_order = ["parent_action"]

    executor, _store = _executor(tmp_path, Perception(), Execution())
    executor.set_sub_skill_provider(lambda _name: child)

    outcome, _failure, _proposition_id = executor.run_skill(parent)

    assert outcome == "Suspended"
    assert calls == ["child_action"]


def test_already_satisfied_goal_does_not_execute_actions(tmp_path: Path):
    state = YBSkillState()
    state.set_bool("ok", True)

    class Perception(YBPerception):
        def observe(self):
            return state, None

    calls: list[str] = []

    class Execution(YBActionExecution):
        def execute(self, action, state):
            calls.append(action.name)
            return True, None

    skill = YBSkill(name="s", goal="goal")
    skill.actions = [YBSkillAction(name="a", params={}, post_condition=YBCondition("ok == true"))]
    skill.fallback_order = ["a"]

    executor, _store = _executor(tmp_path, Perception(), Execution())
    outcome, _failure, _proposition_id = executor.run_skill(skill)

    assert outcome == "Succeeded"
    assert calls == []


def test_windows_demo_never_kills_browser_processes(tmp_path: Path, monkeypatch):
    from demos import main_windows

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main_windows.YBSkillExecutor, "run_skill", lambda self, skill: ("Succeeded", None, None))
    calls: list[list[str]] = []

    def fake_run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(main_windows.subprocess, "run", fake_run)
    main_windows.main()

    assert not any(args and args[0] == "taskkill" for args in calls)


def test_windows_perception_isolates_demo_from_preexisting_browsers(monkeypatch):
    from demos import main_windows

    launched = [False]

    def fake_run(args, **kwargs):
        return subprocess.CompletedProcess(args, 0, stdout=b"chrome.exe\r\n", stderr=b"")

    monkeypatch.setattr(main_windows.subprocess, "run", fake_run)
    perception = main_windows.YBWindowsPerception(lambda: launched[0])

    state, error = perception.observe()
    assert error is None
    assert state.get("browser_running") is False

    launched[0] = True
    state, _ = perception.observe()
    assert state.get("browser_running") is True

    perception.ignore_running_once()
    state, _ = perception.observe()
    assert state.get("browser_running") is False
    state, _ = perception.observe()
    assert state.get("browser_running") is True


def test_windows_executor_honors_allowed_macos_command_after_normalization(monkeypatch):
    from demos import main_windows

    shell = main_windows.YBWindowsShellExecutor()
    shell.allow_command('open -a "Google Chrome"')
    launched: list[str] = []

    def fake_popen(cmd, **kwargs):
        launched.append(cmd)
        return object()

    monkeypatch.setattr(main_windows.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(main_windows.time, "sleep", lambda _seconds: None)
    action = YBSkillAction(name="open", params={"command": 'open -a "Google Chrome"'})

    ok, error = shell.execute(action, YBSkillState())

    assert ok is True
    assert error is None
    assert launched == ["start chrome"]
    assert shell.has_launched is True


def test_http_navigation_failure_is_not_reported_as_success(monkeypatch):
    from demos import main_http

    perception = main_http.YBHttpPerception()

    class BrokenOpener:
        def open(self, *args, **kwargs):
            raise OSError("network down")

    perception.opener = BrokenOpener()
    executor = main_http.YBHttpExecutor(perception)
    action = YBSkillAction(
        name="navigate",
        params={"action_type": "navigate", "url": "not-a-url"},
    )

    ok, error = executor.execute(action, YBSkillState())

    assert ok is False
    assert error is not None


def test_http_navigation_rejects_loopback_before_network(monkeypatch):
    from demos import main_http

    perception = main_http.YBHttpPerception()
    opened: list[str] = []

    class RecordingOpener:
        def open(self, url, *args, **kwargs):
            opened.append(url)
            raise OSError("should not be reached")

    perception.opener = RecordingOpener()
    executor = main_http.YBHttpExecutor(perception)
    action = YBSkillAction(
        name="navigate",
        params={"action_type": "navigate", "url": "http://127.0.0.1:8080/"},
    )

    ok, error = executor.execute(action, YBSkillState())

    assert ok is False
    assert error is not None
    assert opened == []


def test_http_post_data_rejects_non_demo_hosts_before_network(monkeypatch):
    from demos import main_http

    perception = main_http.YBHttpPerception()
    opened: list[str] = []

    class RecordingOpener:
        def open(self, *args, **kwargs):
            opened.append(args)
            raise OSError("should not be reached")

    perception.opener = RecordingOpener()
    monkeypatch.setattr(main_http.urllib.request, "urlopen", lambda *a, **k: opened.append(a))
    executor = main_http.YBHttpExecutor(perception)
    action = YBSkillAction(
        name="post",
        params={"action_type": "post_data", "url": "https://example.com/", "data": {}},
    )

    ok, error = executor.execute(action, YBSkillState())

    assert ok is False
    assert error is not None
    assert opened == []
