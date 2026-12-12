"""Generic adapter for Skills whose observable workflow is CLI + JSON.

The adapter is deliberately narrower than a shell: observation is a fixed argv
command, execution must match an explicit argv prefix, and an optional resource
flag pins the target resource. It never invokes a shell.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).parent.parent))

from converter.command_line import split_command
from ybkit import YBActionExecution, YBPerception, YBSkillState

Runner = Callable[..., subprocess.CompletedProcess]
_PATH_TOKEN = re.compile(r"\.([A-Za-z_][\w-]*)|\[(\d+)\]")
_MISSING = object()


def _default_runner(args: list[str], timeout: float, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        shell=False,
    )


def _parse_path(path: str, value):
    if not isinstance(path, str) or not path.startswith("$"):
        raise ValueError(f"JSON path must start with '$': {path!r}")
    current = value
    index = 1
    while index < len(path):
        match = _PATH_TOKEN.match(path, index)
        if match is None:
            raise ValueError(f"unsupported JSON path: {path!r}")
        key, array_index = match.groups()
        if key is not None:
            if not isinstance(current, dict) or key not in current:
                return _MISSING
            current = current[key]
        else:
            position = int(array_index)
            if not isinstance(current, list) or position >= len(current):
                return _MISSING
            current = current[position]
        index = match.end()
    return current


def _state_from_json(data, state_map: dict) -> YBSkillState:
    state = YBSkillState()
    for key, rule in state_map.items():
        value = _parse_path(rule["path"], data)
        if rule.get("exists") is True:
            state.set_bool(key, value is not _MISSING)
            continue
        if value is _MISSING:
            value = rule.get("default", _MISSING)
        if value is _MISSING:
            continue
        if isinstance(value, bool):
            state.set_bool(key, value)
        elif isinstance(value, (int, float)):
            state.set_number(key, value)
        else:
            state._values[key] = value
    return state


class CliJsonPerception(YBPerception):
    def __init__(self, spec: dict, runner: Runner | None = None,
                 timeout: float = 10.0, env: dict | None = None) -> None:
        self.spec = spec
        self._runner = runner or _default_runner
        self._timeout = timeout
        self._env = env
        self.last_error = ""

    def observe(self) -> tuple[YBSkillState, Exception | None]:
        try:
            result = self._runner(self.spec["observe_command"], self._timeout, self._env)
        except Exception as exc:
            self.last_error = str(exc)
            return YBSkillState(), exc
        if result.returncode != 0 and not self.spec.get("observe_allow_nonzero", False):
            error = RuntimeError(result.stderr.strip() or f"observe command exited {result.returncode}")
            self.last_error = str(error)
            return YBSkillState(), error
        try:
            data = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            error = ValueError("observe command output was not JSON")
            self.last_error = str(error)
            return YBSkillState(), error
        state = _state_from_json(data, self.spec["state_map"])
        state._values["last_execution_error"] = self.last_error
        return state, None


class CliJsonExecution(YBActionExecution):
    def __init__(self, perception: CliJsonPerception, runner: Runner | None = None) -> None:
        self._perception = perception
        self._runner = runner or perception._runner
        self._timed_out_actions: set[str] = set()

    def _fail(self, error: Exception):
        self._perception.last_error = str(error)
        return False, error

    def execute(self, action, state: YBSkillState) -> tuple[bool, Exception | None]:
        # --- Script action: resolve script:<name> from adapter spec ---
        if action.kind == "script":
            return self._execute_script(action)
        # --- Shell action: existing allowlist + resource pin ---
        command = action.params.get("command", "")
        if not isinstance(command, str) or not command.strip():
            return self._fail(ValueError("command must be a non-empty string"))
        try:
            args = split_command(command)
        except ValueError as exc:
            return self._fail(exc)
        if not any(args[:len(prefix)] == prefix for prefix in self._perception.spec["allowed_prefixes"]):
            return self._fail(ValueError("command is outside the adapter allowlist"))
        flag = self._perception.spec.get("resource_flag")
        expected = self._perception.spec.get("resource_value")
        if flag is not None:
            values = []
            for index, token in enumerate(args):
                if token == flag:
                    values.append(args[index + 1] if index + 1 < len(args) else None)
                elif token.startswith(flag + "="):
                    values.append(token[len(flag) + 1:])
            if not values:
                return self._fail(ValueError(f"command must pin resource flag {flag}"))
            if any(value != expected for value in values):
                return self._fail(ValueError(
                    f"command resource must match configured resource: {expected}"
                ))
        # --- Timeout contract: framework always injects, never bare exec ---
        timeout = self._perception._timeout
        if timeout <= 0:
            return self._fail(ValueError(
                "timeout contract violated: no timeout configured for command execution"
            ))
        try:
            result = self._runner(args, timeout, self._perception._env)
        except subprocess.TimeoutExpired:
            # Track retry-after-timeout: same action retried after timeout = defect
            self._timed_out_actions.add(action.name)
            return self._fail(TimeoutError(
                f"command timed out after {timeout}s: {command[:80]}"
            ))
        except Exception as exc:
            return self._fail(exc)
        if result.returncode != 0 and not self._perception.spec.get("execution_allow_nonzero", False):
            return self._fail(RuntimeError(result.stderr.strip() or f"command exited {result.returncode}"))
        self._perception.last_error = ""
        return True, None

    def _execute_script(self, action) -> tuple[bool, Exception | None]:
        """Execute a script action: resolve script:<name>, enforce timeout + JSON."""
        scripts = self._perception.spec.get("scripts", {})
        script_name = action.params.get("script", "")
        if not script_name:
            return self._fail(ValueError("script action requires 'script' param"))
        script_path = scripts.get(script_name)
        if script_path is None:
            return self._fail(ValueError(f"unknown script: {script_name!r}"))
        script_file = Path(script_path)
        if not script_file.is_file():
            return self._fail(ValueError(f"script file not found: {script_path}"))
        timeout = self._perception._timeout
        if timeout <= 0:
            return self._fail(ValueError(
                "timeout contract violated: no timeout configured for script execution"
            ))
        try:
            result = self._runner(
                [sys.executable, str(script_file)],
                timeout, self._perception._env,
            )
        except subprocess.TimeoutExpired:
            self._timed_out_actions.add(action.name)
            return self._fail(TimeoutError(
                f"script timed out after {timeout}s: {script_name}"
            ))
        except Exception as exc:
            return self._fail(exc)
        # Script stdout must be JSON (reuse observe contract)
        try:
            data = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            return self._fail(ValueError(
                f"script stdout is not valid JSON: {exc}"
            ))
        if not isinstance(data, dict):
            return self._fail(ValueError("script stdout must be a JSON object"))
        # Feed script output into perception state map
        state = _state_from_json(data, self._perception.spec["state_map"])
        state._values["last_execution_error"] = self._perception.last_error
        self._perception.last_state = state
        self._perception.last_error = ""
        return True, None


def build_cli_json_adapter(spec: dict, runner: Runner | None = None,
                           timeout: float = 10.0, env: dict | None = None) -> dict:
    if spec.get("kind") != "cli_json":
        raise ValueError("only cli_json adapters are supported")
    perception = CliJsonPerception(spec, runner=runner, timeout=timeout, env=env)
    return {"perception": perception, "execution": CliJsonExecution(perception, runner=runner)}
