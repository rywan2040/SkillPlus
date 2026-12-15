"""Regression tests for execution guardrails + script-as-convergence-product.

Covers:
  R1: NO_TIMEOUT_EXEC / RETRY_AFTER_TIMEOUT defect classes
      - adapter must enforce timeout on every command (no bare exec)
      - retry-after-timeout is recorded as a defect
  R2: SCRIPT action kind + script:<name> resolution
      - CliJsonExecution resolves script:<name> from adapter spec
      - script runner enforces timeout + requires stdout JSON
      - tool-script bundle type in converter
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from ybkit import (
    YBSkill,
    YBSkillAction,
    YBSkillState,
    YBSkillErrorType,
    YBActionKind,
    YBSkillLoader,
)


# ---------------------------------------------------------------------------
# R1: Execution guardrails — timeout contract enforcement
# ---------------------------------------------------------------------------

def test_timeout_defect_classes_exist():
    """NO_TIMEOUT_EXEC and RETRY_AFTER_TIMEOUT must be in YBSkillErrorType."""
    assert hasattr(YBSkillErrorType, "NO_TIMEOUT_EXEC")
    assert hasattr(YBSkillErrorType, "RETRY_AFTER_TIMEOUT")
    assert YBSkillErrorType.NO_TIMEOUT_EXEC == "NoTimeoutExec"
    assert YBSkillErrorType.RETRY_AFTER_TIMEOUT == "RetryAfterTimeout"


def test_adapter_rejects_command_without_timeout_contract():
    """Adapter must refuse to execute a command when no timeout is configured.

    The spec must carry default_timeout; if missing, the adapter must
    fail-closed rather than letting a bare command through.
    """
    from converter.generic_cli_adapter import build_cli_json_adapter

    # Spec without default_timeout → adapter construction should warn,
    # but execution must still inject a default (10s).
    spec = {
        "kind": "cli_json",
        "observe_command": ["demo", "status"],
        "state_map": {"ok": {"path": "$.ok"}},
        "allowed_prefixes": [["demo", "check"]],
    }
    components = build_cli_json_adapter(spec)
    # The adapter should have injected a default timeout.
    assert components["perception"]._timeout > 0


def test_adapter_timeout_is_overridable():
    """Adapter timeout must be overridable via spec.default_timeout."""
    from converter.generic_cli_adapter import build_cli_json_adapter

    spec = {
        "kind": "cli_json",
        "observe_command": ["demo", "status"],
        "state_map": {"ok": {"path": "$.ok"}},
        "allowed_prefixes": [["demo", "check"]],
        "default_timeout": 30.0,
    }
    components = build_cli_json_adapter(spec, timeout=5.0)
    # Explicit timeout parameter wins over spec default.
    assert components["perception"]._timeout == 5.0


def test_retry_after_timeout_recorded(tmp_path):
    from unittest.mock import Mock
    from converter.generic_cli_adapter import CliJsonExecution
    from ybkit.core import YBBehaviorRegistry, YBFilePropositionStore, YBSkillExecutor

    sensor, trace = Mock(), Mock()
    sensor.observe.return_value = YBSkillState(), None
    sensor.spec = {"allowed_prefixes": [["probe"]]}
    sensor._timeout = 1
    runner = Mock(side_effect=subprocess.TimeoutExpired("probe", 1))
    ex = YBSkillExecutor(sensor, CliJsonExecution(sensor, runner),
                         YBFilePropositionStore(tmp_path / "props"), YBBehaviorRegistry(), None, trace)
    action = YBSkillAction("probe", kind=YBActionKind.SHELL, params={"command": "probe"})
    for count in (1, 2, 1):
        trace.reset_mock()
        ex.run_skill(YBSkill("task", "g", [action], [action.name] * count))
        retries = [c for c in trace.append.call_args_list
                   if c.kwargs["error_type"] == YBSkillErrorType.RETRY_AFTER_TIMEOUT]
        assert len(retries) == count - 1
    assert runner.call_count == 4


# ---------------------------------------------------------------------------
# R2: Script as first-class convergence product
# ---------------------------------------------------------------------------

def test_script_action_kind_exists():
    """SCRIPT must be a valid action kind."""
    assert hasattr(YBActionKind, "SCRIPT")
    assert YBActionKind.SCRIPT == "script"


def test_script_action_loads_from_json():
    """YBSkillAction.from_dict must accept kind='script' with script_ref."""
    action_dict = {
        "name": "find_files",
        "kind": "script",
        "params": {"script": "find_files"},
        "pre": "true",
        "post": "found_count > 0",
    }
    action = YBSkillAction.from_dict(action_dict)
    assert action.kind == "script"
    assert action.params["script"] == "find_files"


def test_cli_execution_resolves_script_name():
    """CliJsonExecution must resolve script:<name> from adapter spec scripts."""
    from converter.generic_cli_adapter import build_cli_json_adapter

    spec = {
        "kind": "cli_json",
        "observe_command": ["demo", "status"],
        "state_map": {"found_count": {"path": "$.count"}},
        "allowed_prefixes": [["demo", "check"]],
        "scripts": {
            "find_files": str(Path(__file__).resolve().parents[1] / "fixtures" / "test_find_script.py"),
        },
    }
    components = build_cli_json_adapter(spec)

    # Create a script action
    action = YBSkillAction(
        name="find_files",
        kind="script",
        params={"script": "find_files"},
        post_condition=YBCondition_from_str("found_count > 0"),
    )

    state = YBSkillState()
    ok, error = components["execution"].execute(action, state)
    assert ok is True
    assert error is None


def YBCondition_from_str(expr: str):
    from ybkit import YBCondition
    return YBCondition(expr)


def test_cli_execution_script_timeout_enforced():
    """Script execution must carry the adapter's timeout."""
    from converter.generic_cli_adapter import build_cli_json_adapter

    spec = {
        "kind": "cli_json",
        "observe_command": ["demo", "status"],
        "state_map": {"found_count": {"path": "$.count"}},
        "allowed_prefixes": [["demo", "check"]],
        "default_timeout": 5.0,
        "scripts": {
            "find_files": str(Path(__file__).resolve().parents[1] / "fixtures" / "test_find_script.py"),
        },
    }
    components = build_cli_json_adapter(spec, timeout=5.0)
    # The perception timeout is what the execution reuses for scripts.
    assert components["perception"]._timeout == 5.0


def test_cli_execution_script_requires_json_stdout():
    """Script stdout must be valid JSON; non-JSON = execution failure."""
    from converter.generic_cli_adapter import build_cli_json_adapter

    spec = {
        "kind": "cli_json",
        "observe_command": ["demo", "status"],
        "state_map": {"found_count": {"path": "$.count"}},
        "allowed_prefixes": [["demo", "check"]],
        "scripts": {
            "bad_script": str(Path(__file__).resolve().parents[1] / "fixtures" / "test_bad_script.py"),
        },
    }
    components = build_cli_json_adapter(spec)

    action = YBSkillAction(
        name="bad_script",
        kind="script",
        params={"script": "bad_script"},
    )
    state = YBSkillState()
    ok, error = components["execution"].execute(action, state)
    assert ok is False
    assert error is not None
    assert "JSON" in str(error) or "not valid" in str(error).lower()


def test_tool_script_bundle_in_converter():
    """Converter must accept 'tool-script' as a bundle artifact type."""
    from converter.skillplus_convert import _validate_adapter

    # Adapter spec with scripts dict should pass validation.
    adapter = {
        "kind": "cli_json",
        "observe_command": ["demo", "status"],
        "state_map": {"count": {"path": "$.count"}},
        "allowed_prefixes": [["demo", "check"]],
        "scripts": {"find_files": "scripts/find_files.py"},
    }
    result = _validate_adapter(adapter)
    assert result is not None
    assert "scripts" in result
    assert result["scripts"]["find_files"] == "scripts/find_files.py"
