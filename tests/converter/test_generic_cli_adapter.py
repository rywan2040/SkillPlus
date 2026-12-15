"""Tests for the generic read-only CLI/JSON adapter."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from converter.generic_cli_adapter import _parse_path, build_cli_json_adapter
from ybkit import YBSkillAction, YBSkillState


def test_json_path_parser_rejects_bad_suffix_even_after_missing_key():
    for path in ("$.missing.", "$.missing[0]oops", "$.missing["):
        try:
            _parse_path(path, {})
        except ValueError as exc:
            assert "unsupported JSON path" in str(exc)
        else:
            raise AssertionError(f"invalid path was accepted: {path}")


def test_cli_json_perception_maps_nested_paths_defaults_and_exists():
    spec = {
        "kind": "cli_json",
        "observe_command": ["demo", "status"],
        "state_map": {
            "ok": {"path": "$.items[0].ok"},
            "count": {"path": "$.count"},
            "missing": {"path": "$.missing", "default": "fallback"},
            "found": {"path": "$.items[0]", "exists": True},
        },
        "allowed_prefixes": [["demo", "check"]],
    }
    calls = []

    def runner(args, timeout, env=None):
        calls.append(args)
        return subprocess.CompletedProcess(
            args,
            0,
            stdout=json.dumps({"items": [{"ok": True}], "count": 2}),
            stderr="",
        )

    components = build_cli_json_adapter(spec, runner=runner)
    state, error = components["perception"].observe()

    assert error is None
    assert state.get("ok") is True
    assert state.get("count") == 2
    assert state.get("missing") == "fallback"
    assert state.get("found") is True
    assert calls == [["demo", "status"]]


def test_cli_json_execution_rejects_wrong_resource_before_network():
    spec = {
        "kind": "cli_json",
        "observe_command": ["demo", "status", "--repo", "owner/target"],
        "state_map": {"ok": {"path": "$.ok"}},
        "allowed_prefixes": [["demo", "check"]],
        "resource_flag": "--repo",
        "resource_value": "owner/target",
    }
    calls = []

    def runner(args, timeout, env=None):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout='{"ok": true}', stderr="")

    components = build_cli_json_adapter(spec, runner=runner)
    action = YBSkillAction(
        name="check",
        kind="shell",
        params={"command": "demo check --repo other/private"},
    )

    ok, error = components["execution"].execute(action, YBSkillState())

    assert ok is False
    assert error is not None and "resource" in str(error)
    assert calls == []


def test_cli_json_execution_rejects_equals_form_resource_override():
    spec = {
        "kind": "cli_json",
        "observe_command": ["demo", "status", "--repo", "owner/target"],
        "state_map": {"ok": {"path": "$.ok"}},
        "allowed_prefixes": [["demo", "check"]],
        "resource_flag": "--repo",
        "resource_value": "owner/target",
    }
    calls = []

    def runner(args, timeout, env=None):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")

    components = build_cli_json_adapter(spec, runner=runner)
    action = YBSkillAction(
        name="check",
        kind="shell",
        params={"command": "demo check --repo owner/target --repo=other/private"},
    )

    ok, error = components["execution"].execute(action, YBSkillState())

    assert ok is False
    assert error is not None and "resource" in str(error)
    assert calls == []


def test_cli_json_execution_rejects_non_allowlisted_command_before_network():
    spec = {
        "kind": "cli_json",
        "observe_command": ["demo", "status"],
        "state_map": {"ok": {"path": "$.ok"}},
        "allowed_prefixes": [["demo", "check"]],
    }
    calls = []

    def runner(args, timeout, env=None):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout='{"ok": true}', stderr="")

    components = build_cli_json_adapter(spec, runner=runner)
    action = YBSkillAction(name="bad", kind="shell", params={"command": "demo delete"})

    ok, error = components["execution"].execute(action, YBSkillState())

    assert ok is False
    assert error is not None and "allowlist" in str(error)
    assert calls == []


def test_cli_json_execution_accepts_human_readable_action_output():
    spec = {
        "kind": "cli_json",
        "observe_command": ["demo", "status"],
        "state_map": {"ok": {"path": "$.ok"}},
        "allowed_prefixes": [["demo", "check"]],
    }

    def runner(args, timeout, env=None):
        return subprocess.CompletedProcess(args, 0, stdout="check completed\n", stderr="")

    components = build_cli_json_adapter(spec, runner=runner)
    action = YBSkillAction(name="check", kind="shell", params={"command": "demo check"})

    ok, error = components["execution"].execute(action, YBSkillState())

    assert ok is True
    assert error is None


def test_cli_json_adapter_can_accept_nonzero_exit_with_json_evidence():
    spec = {
        "kind": "cli_json",
        "observe_command": ["demo", "report"],
        "observe_allow_nonzero": True,
        "execution_allow_nonzero": True,
        "state_map": {"ok": {"path": "$.ok"}},
        "allowed_prefixes": [["demo", "report"]],
    }

    def runner(args, timeout, env=None):
        return subprocess.CompletedProcess(args, 1, stdout='{"ok": false}', stderr="")

    components = build_cli_json_adapter(spec, runner=runner)
    state, observe_error = components["perception"].observe()
    action = YBSkillAction(name="report", kind="shell", params={"command": "demo report"})
    ok, execute_error = components["execution"].execute(action, state)

    assert observe_error is None
    assert state.get("ok") is False
    assert ok is True
    assert execute_error is None


def test_script_action_passes_args_as_argv_positionals(tmp_path):
    script = tmp_path / "echo_args.py"
    script.write_text("import json, sys\nprint(json.dumps({'ok': True, 'args': sys.argv[1:]}))\n", encoding="utf-8")
    calls = []
    spec = {
        "kind": "cli_json",
        "observe_command": ["demo", "status"],
        "state_map": {"ok": {"path": "$.ok"}},
        "allowed_prefixes": [["demo", "check"]],
        "scripts": {"echo_args": str(script)},
    }

    def runner(args, timeout, env=None):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout='{"ok": true}', stderr="")

    components = build_cli_json_adapter(spec, runner=runner)
    action = YBSkillAction(
        name="echo_args",
        kind="script",
        params={"script": "echo_args", "args": ["two words", "--limit", "10"]},
    )

    ok, error = components["execution"].execute(action, YBSkillState())

    assert ok is True
    assert error is None
    assert calls[0][0]  # interpreter
    assert calls[0][1:] == [str(script), "two words", "--limit", "10"]


def test_script_action_rejects_non_string_args_before_running(tmp_path):
    script = tmp_path / "noop.py"
    script.write_text("print('{}')\n", encoding="utf-8")
    calls = []
    spec = {
        "kind": "cli_json",
        "observe_command": ["demo", "status"],
        "state_map": {"ok": {"path": "$.ok"}},
        "allowed_prefixes": [["demo", "check"]],
        "scripts": {"noop": str(script)},
    }

    def runner(args, timeout, env=None):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="{}", stderr="")

    components = build_cli_json_adapter(spec, runner=runner)
    action = YBSkillAction(
        name="noop", kind="script", params={"script": "noop", "args": ["ok", 3]}
    )

    ok, error = components["execution"].execute(action, YBSkillState())

    assert ok is False
    assert error is not None and "list of strings" in str(error)
    assert calls == []


def test_everything_find_missing_query_fails():
    script = Path(__file__).resolve().parents[2] / "scripts" / "everything_find.py"
    components = build_cli_json_adapter({
        "kind": "cli_json", "observe_command": ["demo", "status"],
        "state_map": {"ok": {"path": "$.ok"}}, "scripts": {"find": str(script)},
    })
    action = YBSkillAction(name="find", kind="script", params={"script": "find"})
    ok, error = components["execution"].execute(action, YBSkillState())
    assert not ok and "exited 2" in str(error)


def test_script_action_rejects_nonzero_exit_even_with_valid_json(tmp_path):
    script = tmp_path / "failed.py"
    script.write_text("print('{\"ok\": true}')\n", encoding="utf-8")
    spec = {
        "kind": "cli_json",
        "observe_command": ["demo", "status"],
        "state_map": {"ok": {"path": "$.ok"}},
        "allowed_prefixes": [["demo", "check"]],
        "scripts": {"failed": str(script)},
    }

    def runner(args, timeout, env=None):
        return subprocess.CompletedProcess(args, 7, stdout='{"ok": true}', stderr="")

    components = build_cli_json_adapter(spec, runner=runner)
    action = YBSkillAction(name="failed", kind="script", params={"script": "failed"})

    ok, error = components["execution"].execute(action, YBSkillState())

    assert ok is False
    assert error is not None and "exited 7" in str(error)
