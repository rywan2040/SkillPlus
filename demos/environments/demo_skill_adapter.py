"""End-to-end market Skill adaptation demo.

A real SKILL.md is read by an Agent-backed compiler, compiled into YBSkill,
then executed by the behavior module. The first draft is intentionally naive:
it forgets --repo and --json. The Agent reads the resulting feedback and proposes a better
seed; the behavior module verifies and internalizes it.

Default mode uses a deterministic fake gh runner. Pass --live to use real gh.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from adapters.github_actions import build as build_github_adapter
from converter.skillmd_compiler import SkillMdGuidanceCompiler, read_skill_md
from ybkit import (
    YBAutonomousConvergence,
    YBBehaviorRegistry,
    YBBehaviorSynthesizer,
    YBCollaborativeConvergence,
    YBClarificationSink,
    YBConvergenceScheduler,
    YBDimensionKind,
    YBFilePropositionStore,
    YBSkillExecutor,
    YBSkillLoader,
    YBTraceLog,
    configure_utf8_output,
)

SOURCE_SKILL = ROOT / "market_skills" / "github" / "SKILL.md"
DRAFT_SKILL = ROOT / "skills" / "github_actions_status.json"


class FakeGitHubRunner:
    """Deterministic read-only gh run list test double."""

    def __init__(self, repo: str) -> None:
        self.repo = repo
        self.calls: list[list[str]] = []
        self.latest = [{
            "databaseId": 48827774507,
            "status": "completed",
            "conclusion": "success",
            "url": f"https://github.com/{repo}/actions/runs/48827774507",
        }]

    def __call__(self, args, timeout, env=None):
        self.calls.append(args)
        if len(args) < 3 or args[1:3] != ["run", "list"]:
            return subprocess.CompletedProcess(args, 2, stdout="", stderr="unsupported command")
        if "--json" not in args:
            return subprocess.CompletedProcess(
                args, 0,
                stdout="RUN ID  STATUS    CONCLUSION\n48827774507  completed  success\n",
                stderr="",
            )
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(self.latest), stderr="")


class NoHumanSink(YBClarificationSink):
    def ask(self, question: str, proposition_id: str):
        return None


class GitHubActionsAgentSynthesizer(YBBehaviorSynthesizer):
    """The Agent side: consume feedback and propose a candidate behavior seed."""

    def __init__(self, repo: str) -> None:
        self.repo = repo
        self.calls = 0

    def synthesize(self, p, state, behavior, feedback=None):
        self.calls += 1
        feedback_text = feedback.summary() if feedback and feedback.to_dicts() else "无命题反馈"
        reality_text = state.get("last_execution_error") or "无执行错误"
        print(f"  [Agent] 收到行为模块请求，命题反馈：{feedback_text}；现实错误：{reality_text}")
        return [{
            "kind": YBDimensionKind.ENTRY_ALIAS,
            "action_params": {
                "command": (
                    f"gh run list --repo {self.repo} --limit 1 "
                    "--json status,conclusion,url,databaseId"
                ),
            },
            "verify_expr": "report_generated == true && run_found == true && run_conclusion == 'success'",
            "env_guard": "repo_accessible == true",
            "source_path": "llm:github-actions-json",
        }]


def draft_from_market_skill(skill_md: str, known_state_keys=None):
    """Deterministic stand-in for the Agent/LLM drafting step.

    A real deployment sends `skill_md` to the LLM and asks for YBSkill JSON.
    The draft still must pass YBSkillLoader before the behavior module sees it.
    """
    if "GitHub" not in skill_md or "gh" not in skill_md:
        raise ValueError("source SKILL.md does not describe the GitHub CLI workflow")
    return json.loads(DRAFT_SKILL.read_text(encoding="utf-8"))


def run_demo(repo: str, live: bool, gh: str, workspace: Path) -> int:
    workspace.mkdir(parents=True, exist_ok=True)
    for name in ("propositions.ndjson", "behaviors.ndjson", "trace.ndjson"):
        path = workspace / name
        if path.exists():
            path.unlink()

    source = read_skill_md(SOURCE_SKILL)
    task = f"Task: check the latest GitHub Actions run for {repo} and confirm success."
    compiler = SkillMdGuidanceCompiler(draft_from_market_skill)
    skill_json = compiler.compile(source + "\n\n" + task)
    skill, error = YBSkillLoader().load_from_json(skill_json)
    if skill is None:
        print(f"Skill compilation failed: {error}")
        return 1

    print("=" * 72)
    print("  市场 Skill → YBSkill → Agent 协作 → 行为模块验证/内化")
    print("=" * 72)
    print(f"  source: {SOURCE_SKILL}")
    print(f"  repo: {repo}")
    print(f"  mode: {'live gh' if live else 'fake gh'}")

    runner = None if live else FakeGitHubRunner(repo)
    components = build_github_adapter(repo, gh=gh, runner=runner)
    store = YBFilePropositionStore(workspace / "propositions.ndjson")
    registry = YBBehaviorRegistry(workspace / "behaviors.ndjson")
    trace = YBTraceLog(workspace / "trace.ndjson")
    agent = GitHubActionsAgentSynthesizer(repo)
    scheduler = YBConvergenceScheduler(
        YBAutonomousConvergence(synthesizer=agent, registry=registry),
        YBCollaborativeConvergence(NoHumanSink()),
        store,
        max_attempts=3,
        synthesizer=agent,
        registry=registry,
    )
    executor = YBSkillExecutor(
        perception=components["perception"],
        execution=components["execution"],
        store=store,
        registry=registry,
        convergence=scheduler,
        trace=trace,
    )

    outcomes = []
    for index in range(1, 4):
        print(f"\n--- Run {index} ---")
        components["perception"].reset_report()
        outcome, failure, proposition_id = executor.run_skill(skill)
        outcomes.append(outcome)
        print(f"  outcome={outcome} failure={failure.type if failure else '-'} "
              f"proposition={proposition_id or '-'} agent_seed_calls={agent.calls}")

    print("\n  Behavior pool:")
    for row in registry.all_with_status():
        print(f"    intent={row.get('intent')} status={row.get('status')} source={row.get('source')}")

    expected = ["Suspended", "Converged", "Succeeded"]
    ok = outcomes == expected and agent.calls == 1
    print("\n" + "#" * 72)
    print(f"  流程: {' -> '.join(outcomes)}")
    print(f"  Agent 只提出 1 次种子；后续由行为模块直接指挥：{agent.calls == 1}")
    print(f"  结论：{'PASS' if ok else 'FAIL'}")
    print("#" * 72)
    return 0 if ok else 1


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", default="rywan2040/SkillPlus")
    parser.add_argument("--workspace", default=str(ROOT / "workspace" / "skill_adapter_demo"))
    parser.add_argument("--live", action="store_true", help="use real gh instead of the deterministic fake")
    parser.add_argument("--gh", default="", help="absolute path to gh.exe for --live")
    args = parser.parse_args()
    configure_utf8_output()
    gh = args.gh or (shutil.which("gh") if args.live else "gh") or "gh"
    raise SystemExit(run_demo(args.repo, args.live, gh, Path(args.workspace)))


def cli():
    main()


if __name__ == '__main__':
    cli()
