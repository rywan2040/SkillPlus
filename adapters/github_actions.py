"""Domain adapter for the GitHub Actions status SkillPlus case."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from typing import Callable

from ybkit import YBActionExecution, YBPerception, YBSkillState

Runner = Callable[..., subprocess.CompletedProcess]


def _default_runner(args: list[str], timeout: float, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        shell=False,
    )


class GitHubActionsPerception(YBPerception):
    """Read the latest Actions run through the read-only `gh run list` API."""

    def __init__(self, repo: str, gh: str = "gh", runner: Runner | None = None,
                 timeout: float = 10.0, env: dict | None = None) -> None:
        self.repo = repo
        self.gh = gh
        self._runner = runner or _default_runner
        self._timeout = timeout
        self._env = env
        self._report_generated = False
        self.last_error = ""

    def reset_report(self) -> None:
        self._report_generated = False

    def _canonical_args(self) -> list[str]:
        return [
            self.gh, "run", "list", "--repo", self.repo, "--limit", "1",
            "--json", "status,conclusion,url,databaseId",
        ]

    def update_from_runs(self, runs: list[dict], generated: bool = False) -> YBSkillState:
        if generated:
            self._report_generated = True
        state = YBSkillState()
        state.set_bool("gh_available", True)
        state.set_bool("repo_accessible", True)
        state.set_bool("run_found", bool(runs))
        state.set_bool("report_generated", self._report_generated)
        state._values["last_execution_error"] = self.last_error
        latest = runs[0] if runs else {}
        state._values["run_status"] = latest.get("status", "")
        state._values["run_conclusion"] = latest.get("conclusion", "")
        state._values["run_url"] = latest.get("url", "")
        state.set_number("run_id", latest.get("databaseId", 0) or 0)
        return state

    def observe(self) -> tuple[YBSkillState, Exception | None]:
        state = YBSkillState()
        state.set_bool("gh_available", False)
        state.set_bool("repo_accessible", False)
        state.set_bool("run_found", False)
        state.set_bool("report_generated", False)
        state._values["last_execution_error"] = self.last_error
        state._values["run_status"] = ""
        state._values["run_conclusion"] = ""
        state._values["run_url"] = ""
        state.set_number("run_id", 0)
        try:
            result = self._runner(self._canonical_args(), self._timeout, self._env)
        except Exception as e:
            return state, e
        if result.returncode != 0:
            return state, RuntimeError(result.stderr.strip() or f"gh exited {result.returncode}")
        try:
            runs = json.loads(result.stdout)
        except json.JSONDecodeError as e:
            return state, e
        if not isinstance(runs, list) or any(not isinstance(row, dict) for row in runs):
            return state, TypeError("gh run list --json must return a list of objects")
        return self.update_from_runs(runs), None


class GitHubActionsExecution(YBActionExecution):
    """Execute only read-only `gh run list` commands; never invoke a shell."""

    def __init__(self, perception: GitHubActionsPerception, runner: Runner | None = None) -> None:
        self._perception = perception
        self._runner = runner or perception._runner

    def execute(self, action, state: YBSkillState) -> tuple[bool, Exception | None]:
        def fail(error: Exception):
            self._perception.last_error = str(error)
            return False, error

        command = action.params.get("command", "")
        if not isinstance(command, str) or not command.strip():
            return fail(ValueError("command must be a non-empty string"))
        try:
            args = shlex.split(command, posix=os.name != "nt")
        except ValueError as e:
            return fail(e)
        if len(args) < 3 or args[1:3] != ["run", "list"]:
            return fail(ValueError("this adapter only allows read-only 'gh run list' commands"))
        repo_values = [args[i + 1] for i, token in enumerate(args[:-1]) if token == "--repo"]
        if not repo_values:
            return fail(ValueError(
                f"gh run list must pin --repo {self._perception.repo}; "
                "do not rely on the current directory"
            ))
        if any(value != self._perception.repo for value in repo_values):
            return fail(ValueError(
                f"--repo must match the configured repository: {self._perception.repo}"
            ))
        args[0] = self._perception.gh
        try:
            result = self._runner(args, self._perception._timeout, self._perception._env)
        except Exception as e:
            return fail(e)
        if result.returncode != 0:
            return fail(RuntimeError(result.stderr.strip() or f"gh exited {result.returncode}"))
        try:
            runs = json.loads(result.stdout)
        except json.JSONDecodeError as e:
            error = ValueError(
                "gh run list output was not JSON; add --json status,conclusion,url,databaseId"
            )
            error.__cause__ = e
            return fail(error)
        if not isinstance(runs, list) or any(not isinstance(row, dict) for row in runs):
            return fail(TypeError("gh run list --json must return a list of objects"))
        self._perception.last_error = ""
        self._perception.update_from_runs(runs, generated=True)
        return True, None


def build(repo: str, gh: str = "gh", runner: Runner | None = None,
          timeout: float = 10.0, env: dict | None = None) -> dict:
    perception = GitHubActionsPerception(repo, gh=gh, runner=runner, timeout=timeout, env=env)
    return {"perception": perception, "execution": GitHubActionsExecution(perception, runner=runner)}
