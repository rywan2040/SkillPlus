from __future__ import annotations

import os
import subprocess
from typing import Callable

from .state import YBPoint, YBSkillState
from .ports import YBPerception


# ---------------------------------------------------------------------------
# Perception implementations
# ---------------------------------------------------------------------------

class YBScreenshotPerception(YBPerception):
    """Screenshot → recognizer.

    No capture backend is bundled: `capture` is required. The old one-argument
    form fed the recognizer empty bytes, and a perception that fails at observe()
    is silently ignored by the executor — so a missing capturer must fail here,
    at construction, where the caller can still see it.
    """

    def __init__(self, recognizer: Callable[[bytes], YBSkillState],
                 capture: Callable[[], bytes]) -> None:
        if capture is None:
            raise TypeError(
                "YBScreenshotPerception 需要 capture（截图来源）；"
                "只传 recognizer 会把空字节喂给识别器"
            )
        self._recognizer = recognizer
        self._capture = capture

    def observe(self) -> tuple[YBSkillState, Exception | None]:
        try:
            png = self._capture()
        except Exception as e:
            return YBSkillState(), e
        try:
            return self._recognizer(png), None
        except Exception as e:
            return YBSkillState(), e


class YBProcessPerception(YBPerception):
    """Is a process matching one of `needles` running?

    Platform-aware: `ps` on POSIX, `tasklist` on Windows. A failed probe comes
    back as an error instead of being flattened into "nothing is running".
    """

    def __init__(self, needles: list[str] | None = None) -> None:
        self._needles = [n.lower() for n in (needles or ["chrome", "chromium", "safari", "firefox"])]

    def observe(self) -> tuple[YBSkillState, Exception | None]:
        state = YBSkillState()
        state.set_bool("browser_running", False)
        state.set_number("chrome_icon_confidence", 0.40)
        try:
            listing = self._list_processes().lower()
        except Exception as e:
            return state, e
        running = any(n in listing for n in self._needles)
        state.set_bool("browser_running", running)
        state.set_number("chrome_icon_confidence", 0.95 if running else 0.40)
        return state, None

    @staticmethod
    def _list_processes() -> str:
        if os.name == "nt":
            result = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, timeout=5)
            result.check_returncode()
            return result.stdout.decode("utf-8", errors="replace")
        result = subprocess.run(["ps", "-axo", "comm="], capture_output=True, text=True, timeout=5)
        result.check_returncode()
        return result.stdout


class YBCompositePerception(YBPerception):
    def __init__(self, parts: list[YBPerception]) -> None:
        self._parts = parts

    def observe(self) -> tuple[YBSkillState, Exception | None]:
        merged = YBSkillState()
        first_err = None
        for p in self._parts:
            s, err = p.observe()
            if err and first_err is None:
                first_err = err
            for k, v in s.snapshot().items():
                merged._values[k] = YBPoint.from_dict(v) if isinstance(v, dict) and "x" in v and "y" in v else v
        return merged, first_err
