from __future__ import annotations

import os
import subprocess
from typing import Callable

from .state import YBSkillState
from .skills import YBSkillAction
from .ports import YBActionExecution


# ---------------------------------------------------------------------------
# Action execution implementations
# ---------------------------------------------------------------------------

class YBMouseActionExecution(YBActionExecution):
    """Mouse executor. No backend is bundled: inject `click(x, y, double)`.

    Without a backend it reports failure rather than printing and claiming
    success — a stub that always returns ok lets a policy believe it clicked.
    """

    def __init__(self, click: Callable[[float, float, bool], None] | None = None) -> None:
        self._click = click

    def execute(self, action: YBSkillAction, state: YBSkillState) -> tuple[bool, Exception | None]:
        if self._click is None:
            return False, RuntimeError("YBMouseActionExecution 未注入 click（鼠标后端），无法真正点击")
        try:
            x = float(action.params.get("x", 0))
            y = float(action.params.get("y", 0))
        except (TypeError, ValueError) as e:
            return False, e
        try:
            self._click(x, y, action.params.get("click") == "double")
        except Exception as e:
            return False, e
        return True, None


class YBShellActionExecution(YBActionExecution):
    """Shell executor with a platform-aware command prefix.

    Inject `shell=` to run the same action through a test double or a custom
    interpreter; no demo needs to know which OS it is on.
    """

    def __init__(self, shell: list[str] | None = None) -> None:
        self._shell = shell or (["cmd", "/c"] if os.name == "nt" else ["sh", "-c"])

    def execute(self, action: YBSkillAction, state: YBSkillState) -> tuple[bool, Exception | None]:
        cmd = action.params.get("command", "")
        if not cmd:
            return False, None
        try:
            result = subprocess.run(
                [*self._shell, str(cmd)], capture_output=True, text=True,
                timeout=action.timeout,
            )
            ok = result.returncode == 0
            return ok, None if ok else Exception(f"shell exit {result.returncode}: {cmd}")
        except subprocess.TimeoutExpired:
            return False, Exception(f"timeout: {cmd}")
        except Exception as e:
            return False, e
