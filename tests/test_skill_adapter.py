"""Tests for the market SKILL.md -> YBSkill -> behavior-module adapter case."""

from __future__ import annotations

import json
from pathlib import Path

from adapters.github_actions import GitHubActionsExecution, GitHubActionsPerception
from demos.demo_skill_adapter import FakeGitHubRunner, run_demo
from skillmd_compiler import SkillMdGuidanceCompiler, read_skill_md
from ybkit import YBSkillAction, YBSkillLoader, YBSkillState


def test_skillmd_compiler_passes_markdown_to_agent_and_returns_valid_skill():
    source = read_skill_md("market_skills/github/SKILL.md")
    seen = {}

    def drafter(markdown, known_state_keys):
        seen["markdown"] = markdown
        seen["keys"] = known_state_keys
        return json.loads(Path("skills/github_actions_status.json").read_text(encoding="utf-8"))

    compiler = SkillMdGuidanceCompiler(drafter)
    skill_json = compiler.compile(source, {"run_found", "run_conclusion"})
    skill, error = YBSkillLoader().load_from_json(skill_json)

    assert error is None
    assert skill is not None
    assert seen["markdown"] == source
    assert seen["keys"] == {"run_found", "run_conclusion"}


def test_github_adapter_rejects_non_read_only_commands():
    runner = FakeGitHubRunner("owner/repo")
    perception = GitHubActionsPerception("owner/repo", runner=runner)
    execution = GitHubActionsExecution(perception, runner=runner)
    action = YBSkillAction(name="bad", params={"command": "gh repo delete owner/repo --yes"})

    ok, error = execution.execute(action, YBSkillState())

    assert ok is False
    assert error is not None
    assert runner.calls == []


def test_github_adapter_rejects_wrong_repo_before_network():
    runner = FakeGitHubRunner("owner/target")
    perception = GitHubActionsPerception("owner/target", runner=runner)
    execution = GitHubActionsExecution(perception, runner=runner)
    action = YBSkillAction(
        name="list",
        params={"command": "gh run list --repo other/private --limit 1 --json status"},
    )

    ok, error = execution.execute(action, YBSkillState())

    assert ok is False
    assert error is not None and "configured repository" in str(error)
    assert runner.calls == []


def test_naive_gh_command_fails_with_actionable_repo_feedback():
    runner = FakeGitHubRunner("owner/repo")
    perception = GitHubActionsPerception("owner/repo", runner=runner)
    execution = GitHubActionsExecution(perception, runner=runner)
    action = YBSkillAction(name="list", params={"command": "gh run list --limit 1"})

    ok, error = execution.execute(action, YBSkillState())
    state, observe_error = perception.observe()

    assert ok is False
    assert error is not None and "--repo" in str(error)
    assert observe_error is None
    assert state.get("last_execution_error") == str(error)
    assert state.get("report_generated") is False


def test_market_skill_demo_converges_then_reuses_verified_behavior(tmp_path: Path, capsys):
    code = run_demo("owner/repo", live=False, gh="gh", workspace=tmp_path)
    output = capsys.readouterr().out

    assert code == 0
    assert "Suspended -> Converged -> Succeeded" in output
    assert "Agent 只提出 1 次种子" in output
    assert "status=verified" in output
