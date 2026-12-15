"""Tests for the generic SKILL.md -> SkillPlus bundle converter."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

import converter.skillplus_convert as skillplus_convert
from converter.skillplus_convert import (
    ConversionError,
    HermesCommandDrafter,
    convert_skill_md,
    extract_json_object,
)


def test_extract_json_object_accepts_code_fence_and_footer():
    text = '```json\n{"name": "demo", "goal": "check"}\n```\nsession_id: local-123'

    assert extract_json_object(text) == {"name": "demo", "goal": "check"}


def test_extract_json_object_ignores_apostrophes_in_prose_before_json():
    text = "Here's the JSON object: {\"name\": \"demo\"}"

    assert extract_json_object(text) == {"name": "demo"}

    text = "Here's the users' example: '{\"x\":1}' then {\"name\":\"real\"}"
    assert extract_json_object(text) == {"name": "real"}


def test_convert_skill_md_writes_validated_bundle(tmp_path: Path):
    source = tmp_path / "SKILL.md"
    source.write_text("# Demo Skill\nRun `demo check` and verify ok.", encoding="utf-8")
    output = tmp_path / "converted"
    draft = {
        "skill": {
            "name": "demo_check",
            "goal": "run demo check and verify ok",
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
    seen = {}

    def drafter(markdown, known_state_keys):
        seen["markdown"] = markdown
        seen["keys"] = known_state_keys
        return draft

    result = convert_skill_md(
        source,
        output,
        drafter=drafter,
        known_state_keys={"ok"},
    )

    assert result["skill"]["name"] == "demo_check"
    assert seen["markdown"].startswith("# Demo Skill")
    assert seen["keys"] == {"ok"}
    assert json.loads((output / "bundle.json").read_text(encoding="utf-8"))["version"] == 1
    assert json.loads((output / "skill.json").read_text(encoding="utf-8"))["name"] == "demo_check"
    assert json.loads((output / "adapter.json").read_text(encoding="utf-8"))["kind"] == "cli_json"
    assert "demo_check" in (output / "README.md").read_text(encoding="utf-8")


def test_convert_skill_md_readme_uses_existing_bundle_runner_path(tmp_path: Path):
    source = tmp_path / "SKILL.md"
    source.write_text("# Demo", encoding="utf-8")
    output = tmp_path / "converted"

    convert_skill_md(
        source,
        output,
        drafter=lambda markdown, keys: {"skill": {"name": "demo", "actions": []}, "adapter": None},
    )

    readme = (output / "README.md").read_text(encoding="utf-8")
    assert "python converter/run_skill_bundle.py" in readme
    assert "python run_skill_bundle.py" not in readme


def test_convert_skill_md_rejects_invalid_skill_before_writing(tmp_path: Path):
    source = tmp_path / "SKILL.md"
    source.write_text("# Broken", encoding="utf-8")
    output = tmp_path / "converted"

    with pytest.raises(ConversionError, match="YBSkill validation failed"):
        convert_skill_md(
            source,
            output,
            drafter=lambda markdown, keys: {
                "skill": {"name": "broken", "actions": "not-a-list"},
                "adapter": None,
            },
        )

    assert not output.exists()


@pytest.mark.parametrize("path", ["$.missing.", "$.missing[0]oops", "$.missing[", "$..bad"])
def test_convert_skill_md_rejects_runtime_unparseable_json_paths(tmp_path: Path, path: str):
    source = tmp_path / "SKILL.md"
    source.write_text("# Demo", encoding="utf-8")

    with pytest.raises(ConversionError, match="path is invalid: unsupported JSON path"):
        convert_skill_md(
            source,
            tmp_path / "converted",
            drafter=lambda markdown, keys: {
                "skill": {"name": "demo", "actions": []},
                "adapter": {
                    "kind": "cli_json",
                    "observe_command": ["demo", "status"],
                    "state_map": {"ok": {"path": path}},
                    "allowed_prefixes": [["demo", "check"]],
                },
            },
        )

    assert not (tmp_path / "converted").exists()


def test_convert_skill_md_rejects_output_path_that_is_a_file(tmp_path: Path):
    source = tmp_path / "SKILL.md"
    source.write_text("# Demo", encoding="utf-8")
    output = tmp_path / "out"
    output.write_text("occupied", encoding="utf-8")

    with pytest.raises(ConversionError, match="not a directory"):
        convert_skill_md(
            source,
            output,
            drafter=lambda markdown, keys: {
                "skill": {"name": "demo", "actions": []},
                "adapter": None,
            },
        )


def test_convert_skill_md_fills_empty_fallback_order_from_actions(tmp_path: Path):
    source = tmp_path / "SKILL.md"
    source.write_text("# Demo", encoding="utf-8")
    output = tmp_path / "converted"

    bundle = convert_skill_md(
        source,
        output,
        drafter=lambda markdown, keys: {
            "skill": {
                "name": "demo",
                "goal": "check demo",
                "actions": [
                    {"name": "first", "kind": "shell", "params": {"command": "demo first"}},
                    {"name": "second", "kind": "shell", "params": {"command": "demo second"}},
                ],
                "fallback_order": [],
            },
            "adapter": None,
        },
    )

    assert bundle["skill"]["fallback_order"] == ["first", "second"]


def test_convert_skill_md_appends_actions_missing_from_fallback_order(tmp_path: Path):
    source = tmp_path / "SKILL.md"
    source.write_text("# Demo", encoding="utf-8")

    bundle = convert_skill_md(
        source,
        tmp_path / "converted",
        drafter=lambda markdown, keys: {
            "skill": {
                "name": "demo",
                "actions": [
                    {"name": "first", "kind": "shell", "params": {"command": "demo first"}},
                    {"name": "second", "kind": "shell", "params": {"command": "demo second"}},
                ],
                "fallback_order": ["first"],
            },
            "adapter": None,
        },
    )

    assert bundle["skill"]["fallback_order"] == ["first", "second"]


def test_convert_skill_md_applies_placeholder_substitutions(tmp_path: Path):
    source = tmp_path / "SKILL.md"
    source.write_text("# Demo", encoding="utf-8")
    output = tmp_path / "converted"

    bundle = convert_skill_md(
        source,
        output,
        drafter=lambda markdown, keys: {
            "skill": {
                "name": "demo",
                "actions": [{
                    "name": "check",
                    "kind": "shell",
                    "params": {"command": "demo check --repo OWNER/REPO"},
                    "post": "ok == true",
                }],
            },
            "adapter": {
                "kind": "cli_json",
                "observe_command": ["demo", "status", "--repo", "OWNER/REPO"],
                "state_map": {"ok": {"path": "$.ok"}},
                "allowed_prefixes": [["demo", "check"]],
                "resource_flag": "--repo",
                "resource_value": "OWNER/REPO",
            },
            "adapter_notes": "Target: OWNER/REPO",
        },
        substitutions={"OWNER/REPO": "owner/target"},
    )

    assert bundle["skill"]["actions"][0]["params"]["command"].endswith("owner/target")
    assert bundle["adapter"]["observe_command"][-1] == "owner/target"
    assert bundle["adapter"]["resource_value"] == "owner/target"
    assert bundle["adapter_notes"] == "Target: owner/target"


def test_convert_skill_md_includes_bundled_scripts_when_requested(tmp_path: Path):
    source = tmp_path / "SKILL.md"
    source.write_text("# Demo", encoding="utf-8")
    script = tmp_path / "scripts" / "tool.py"
    script.parent.mkdir()
    script.write_text("print('SCRIPT_MARKER')", encoding="utf-8")
    seen = {}

    def drafter(markdown, keys):
        seen["markdown"] = markdown
        return {"skill": {"name": "demo", "actions": []}, "adapter": None}

    convert_skill_md(
        source,
        tmp_path / "converted",
        drafter=drafter,
        include_scripts=True,
    )

    assert "SCRIPT_MARKER" in seen["markdown"]


def test_convert_skill_md_rejects_conditions_with_unproduced_state_keys(tmp_path: Path):
    source = tmp_path / "SKILL.md"
    source.write_text("# Demo", encoding="utf-8")
    output = tmp_path / "converted"

    with pytest.raises(ConversionError, match="not produced by adapter.state_map"):
        convert_skill_md(
            source,
            output,
            drafter=lambda markdown, keys: {
                "skill": {
                    "name": "demo",
                    "actions": [{
                        "name": "check",
                        "kind": "shell",
                        "params": {"command": "demo check"},
                        "post": "ok == true",
                    }],
                },
                "adapter": {
                    "kind": "cli_json",
                    "observe_command": ["demo", "status"],
                    "state_map": {"other": {"path": "$.other"}},
                    "allowed_prefixes": [["demo", "check"]],
                },
            },
            known_state_keys={"ok"},
        )

    assert not output.exists()


def test_hermes_drafter_sends_prompt_on_stdin_and_parses_footer():
    seen = {}

    def runner(command, **kwargs):
        seen["command"] = command
        seen["kwargs"] = kwargs
        return subprocess.CompletedProcess(
            command,
            0,
            stdout='{"skill": {"name": "demo", "actions": []}}\nsession_id: local-1',
            stderr="",
        )

    drafter = HermesCommandDrafter(command=["hermes-test"], timeout=12, runner=runner)
    result = drafter("# Demo\nDo the thing.", {"ok"})

    assert result["skill"]["name"] == "demo"
    assert seen["command"] == ["hermes-test"]
    assert seen["kwargs"]["shell"] is False
    assert seen["kwargs"]["timeout"] == 12
    assert "# Demo" in seen["kwargs"]["input"]
    assert "known_state_keys" in seen["kwargs"]["input"]
    assert '"ok"' in seen["kwargs"]["input"]


def test_stage_directory_recovers_after_interrupted_copy(tmp_path: Path, monkeypatch):
    source = tmp_path / "WindowsApps" / "pkg" / "site-packages"
    source.mkdir(parents=True)
    (source / "ready.txt").write_text("ready", encoding="utf-8")
    target = tmp_path / "staged"
    real_copytree = shutil.copytree

    def interrupted_copy(src, dst):
        Path(dst).mkdir(parents=True)
        (Path(dst) / "partial-only").write_text("partial", encoding="utf-8")
        raise OSError("simulated interruption")

    monkeypatch.setattr(skillplus_convert.shutil, "copytree", interrupted_copy)
    with pytest.raises(ConversionError, match="cannot stage"):
        skillplus_convert._stage_directory(source, target)
    assert not target.exists()

    monkeypatch.setattr(skillplus_convert.shutil, "copytree", real_copytree)
    result = skillplus_convert._stage_directory(source, target)

    assert result == target
    assert (target / "ready.txt").read_text(encoding="utf-8") == "ready"
    assert (target / ".skillplus-stage.json").is_file()


def test_stage_directory_refreshes_when_source_changes(tmp_path: Path):
    source = tmp_path / "WindowsApps" / "pkg" / "site-packages"
    source.mkdir(parents=True)
    (source / "version.txt").write_text("v1", encoding="utf-8")
    target = tmp_path / "staged"
    skillplus_convert._stage_directory(source, target)

    (source / "version.txt").write_text("v2", encoding="utf-8")
    changed = source.stat().st_mtime_ns + 2_000_000_000
    os.utime(source, ns=(changed, changed))
    skillplus_convert._stage_directory(source, target)

    assert (target / "version.txt").read_text(encoding="utf-8") == "v2"


def test_cli_converts_with_injected_drafter(tmp_path: Path, monkeypatch, capsys):
    source = tmp_path / "SKILL.md"
    source.write_text("# Demo", encoding="utf-8")
    output = tmp_path / "out"
    draft = {
        "skill": {
            "name": "demo_cli",
            "goal": "check demo",
            "actions": [{
                "name": "check",
                "kind": "shell",
                "params": {"command": "demo check"},
                "post": "ok == true",
            }],
            "fallback_order": ["check"],
        },
        "adapter": {
            "kind": "cli_json",
            "observe_command": ["demo", "status"],
            "state_map": {"ok": {"path": "$.ok"}},
            "allowed_prefixes": [["demo", "check"]],
        },
    }
    monkeypatch.setattr(skillplus_convert, "HermesCommandDrafter", lambda **kwargs: lambda md, keys: draft)

    code = skillplus_convert.main([str(source), "--out", str(output)])

    assert code == 0
    assert "demo_cli" in capsys.readouterr().out
    assert (output / "bundle.json").is_file()
