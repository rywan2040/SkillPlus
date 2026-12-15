"""Tests for validating and executing converted SkillPlus bundles."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from converter.run_skill_bundle import run_bundle


def _write_bundle(root: Path) -> Path:
    bundle = {
        "version": 1,
        "source": "SKILL.md",
        "skill": {
            "name": "demo_check",
            "goal": "check demo",
            "actions": [{
                "name": "check",
                "kind": "shell",
                "params": {"command": "demo check"},
                "pre": "true",
                "post": "ok == true",
            }],
            "fallback_order": ["check"],
            "sub_skills": [],
        },
        "adapter": {
            "kind": "cli_json",
            "observe_command": ["demo", "status"],
            "state_map": {"ok": {"path": "$.ok"}},
            "allowed_prefixes": [["demo", "check"]],
        },
        "adapter_notes": "",
    }
    root.mkdir(parents=True, exist_ok=True)
    (root / "bundle.json").write_text(json.dumps(bundle), encoding="utf-8")
    return root


def test_run_bundle_executes_allowlisted_command_and_verifies(tmp_path: Path):
    bundle = _write_bundle(tmp_path / "bundle")
    calls = []
    checked = False

    def runner(args, timeout, env=None):
        nonlocal checked
        calls.append(args)
        if args == ["demo", "check"]:
            checked = True
        return subprocess.CompletedProcess(
            args,
            0,
            stdout=json.dumps({"ok": checked}),
            stderr="",
        )

    code = run_bundle(
        bundle,
        execute=True,
        allow_execution=True,
        workspace=tmp_path / "workspace",
        runner=runner,
    )

    assert code == 0
    assert ["demo", "check"] in calls


def test_run_bundle_requires_explicit_execution_opt_in(tmp_path: Path):
    bundle = _write_bundle(tmp_path / "bundle")
    calls = []

    def runner(args, timeout, env=None):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout='{"ok": true}', stderr="")

    code = run_bundle(
        bundle,
        execute=True,
        allow_execution=False,
        workspace=tmp_path / "workspace",
        runner=runner,
    )

    assert code == 2
    assert calls == []


def test_run_bundle_rejects_condition_key_not_produced_by_adapter(tmp_path: Path):
    bundle = _write_bundle(tmp_path / "bundle")
    data = json.loads((bundle / "bundle.json").read_text(encoding="utf-8"))
    data["adapter"]["state_map"] = {"other": {"path": "$.other"}}
    (bundle / "bundle.json").write_text(json.dumps(data), encoding="utf-8")

    code = run_bundle(bundle)

    assert code == 1


def test_run_bundle_reports_invalid_adapter_without_traceback(tmp_path: Path, capsys):
    bundle = _write_bundle(tmp_path / "bundle")
    data = json.loads((bundle / "bundle.json").read_text(encoding="utf-8"))
    del data["adapter"]["observe_command"]
    (bundle / "bundle.json").write_text(json.dumps(data), encoding="utf-8")

    code = run_bundle(bundle)

    assert code == 1
    assert "Bundle validation failed" in capsys.readouterr().out


def test_run_bundle_loads_and_executes_declared_sub_skill(tmp_path: Path):
    bundle = _write_bundle(tmp_path / "bundle")
    data = json.loads((bundle / "bundle.json").read_text(encoding="utf-8"))
    data["skill"]["sub_skills"] = ["child"]
    data["skill"]["actions"] = [{
        "name": "parent_action",
        "kind": "shell",
        "params": {"command": "demo parent"},
        "pre": "true",
        "post": "parent_ok == true",
    }]
    data["skill"]["fallback_order"] = ["parent_action"]
    data["adapter"]["state_map"] = {
        "parent_ok": {"path": "$.parent_ok"},
        "child_ok": {"path": "$.child_ok"},
    }
    data["adapter"]["allowed_prefixes"] = [["demo"]]
    (bundle / "bundle.json").write_text(json.dumps(data), encoding="utf-8")
    child_dir = bundle / "sub_skills"
    child_dir.mkdir()
    (child_dir / "child.json").write_text(json.dumps({
        "name": "child_skill",
        "goal": "complete child work",
        "actions": [{
            "name": "child_action",
            "kind": "shell",
            "params": {"command": "demo child"},
            "pre": "true",
            "post": "child_ok == true",
        }],
        "fallback_order": ["child_action"],
        "sub_skills": [],
    }), encoding="utf-8")

    state = {"parent_ok": False, "child_ok": False}
    calls = []

    def runner(args, timeout, env=None):
        calls.append(args)
        if args == ["demo", "child"]:
            state["child_ok"] = True
        elif args == ["demo", "parent"]:
            state["parent_ok"] = True
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(state), stderr="")

    code = run_bundle(
        bundle,
        execute=True,
        allow_execution=True,
        workspace=tmp_path / "workspace",
        runner=runner,
    )

    assert code == 0
    assert calls.index(["demo", "child"]) < calls.index(["demo", "parent"])


def test_run_bundle_reports_missing_sub_skill_without_traceback(tmp_path: Path, capsys):
    bundle = _write_bundle(tmp_path / "bundle")
    data = json.loads((bundle / "bundle.json").read_text(encoding="utf-8"))
    data["skill"]["sub_skills"] = ["missing"]
    (bundle / "bundle.json").write_text(json.dumps(data), encoding="utf-8")
    assert run_bundle(bundle) == 1
    assert not (bundle / "workspace").exists()
    capsys.readouterr()
    calls = []

    def runner(args, timeout, env=None):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout='{"ok": true}', stderr="")

    code = run_bundle(
        bundle,
        execute=True,
        allow_execution=True,
        workspace=tmp_path / "workspace",
        runner=runner,
    )

    output = capsys.readouterr().out
    assert code == 1
    assert "Sub-skill validation failed" in output
    assert "missing" in output
    assert calls == []


def test_validate_bundle_checks_nested_dependencies(tmp_path, capsys):
    bundle = _write_bundle(tmp_path / "bundle")
    path = bundle / "bundle.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    child = data["skill"]
    child["sub_skills"] = ["child"]
    path.write_text(json.dumps(data), encoding="utf-8")
    children = bundle / "sub_skills"
    children.mkdir()
    (children / "child.json").write_text(json.dumps(child), encoding="utf-8")
    assert run_bundle(path) == 1
    assert "cycle" in capsys.readouterr().out
    child["sub_skills"] = []
    child["actions"][0]["post"] = "unmapped == true"
    (children / "child.json").write_text(json.dumps(child), encoding="utf-8")
    assert run_bundle(path) == 1
    assert "unmapped" in capsys.readouterr().out
