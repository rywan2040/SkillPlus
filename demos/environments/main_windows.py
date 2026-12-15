"""
Real Windows demo: simulate human opening a browser via the convergence framework.

5-run lifecycle:
  Run 1: Old template tries wrong browser (safari) → fails → suspend proposition
  Run 2: Autonomous tries chrome → fails (simulated: model can't confirm it worked) → decay
  Run 3: Autonomous again → fails → more decay
  Run 4: Collaborative → human fills "use msedge" → works → internalized
  Run 5: Internalized msedge → autonomous success

Usage: python main_windows.py
"""

import argparse
import json
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from demos._workspace import demo_workspace
from ybkit import (
    YBActionKind, YBRunOutcome, YBDimensionKind, YBSkillErrorType,
    YBSkillState, YBPoint, YBSkillAction, YBSkill, YBSkillLoader,
    YBScreenshotPerception, YBCompositePerception,
    YBFilePropositionStore, YBTraceLog, YBBehaviorRegistry,
    YBAutonomousConvergence, YBCollaborativeConvergence, YBConvergenceScheduler,
    YBBehaviorSynthesizer, YBBehavior, YBSkillExecutor, YBContextFingerprint,
    configure_utf8_output,
)

# ---------------------------------------------------------------------------
# Real Windows perception: read actual process table
# ---------------------------------------------------------------------------

class YBWindowsPerception:
    """Read real Windows process table to detect browser state."""

    BROWSER_PROCESSES = {
        "chrome": "chrome.exe",
        "msedge": "msedge.exe",
        "firefox": "firefox.exe",
    }

    def __init__(self, launched: Callable[[], bool] | None = None) -> None:
        self._running = False
        self._which = None
        self._actual_running = False
        self._launched = launched
        self._ignore_running_once = False

    def ignore_running_once(self) -> None:
        """Simulate a fresh world for one observation without killing processes."""
        self._ignore_running_once = True

    def observe(self) -> tuple[YBSkillState, Exception | None]:
        state = YBSkillState()
        try:
            # tasklist on Chinese Windows outputs GBK, not UTF-8
            result = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq chrome.exe"],
                capture_output=True, timeout=5,
            )
            chrome_running = b"chrome.exe" in result.stdout.lower()

            result2 = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq msedge.exe"],
                capture_output=True, timeout=5,
            )
            edge_running = b"msedge.exe" in result2.stdout.lower()

            result3 = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq firefox.exe"],
                capture_output=True, timeout=5,
            )
            firefox_running = b"firefox.exe" in result3.stdout.lower()

            actual_running = chrome_running or edge_running or firefox_running
            which = ("chrome" if chrome_running else
                     "msedge" if edge_running else
                     "firefox" if firefox_running else None)
            demo_launched = self._launched() if self._launched is not None else True
            running = actual_running and demo_launched
            if self._ignore_running_once:
                self._ignore_running_once = False
                running = False
                which = None

            self._running = running
            self._which = which
            self._actual_running = actual_running  # raw process table, no demo gate

            state.set_bool("browser_running", running)
            # Store which browser as a number for condition matching
            browser_code = {"chrome": 1, "msedge": 2, "firefox": 3}.get(which, 0)
            state._values["browser_which"] = browser_code
            state._values["browser_name"] = which or "none"

            # Icon confidence: high if we can see a browser, low otherwise
            state.set_number("chrome_icon_confidence", 0.9 if running else 0.3)

        except Exception as e:
            state.set_bool("browser_running", False)
            state.set_number("chrome_icon_confidence", 0.3)
            return state, e

        return state, None



# ---------------------------------------------------------------------------
# Real Windows shell executor: actually launch browsers
# ---------------------------------------------------------------------------

class YBWindowsShellExecutor:
    """Actually launch browsers on Windows.

    The 'allowed' concept simulates: the model's old template has a wrong
    entry (safari doesn't exist on Windows). Only after collaborative
    convergence provides the correct entry (msedge) does it take effect.
    """

    def __init__(self) -> None:
        self._allowed: set[str] = set()
        self._launched = False
        # Old template uses a command that doesn't work on Windows
        self._wrong_commands = {"open -a Safari", "open -a safari"}

    @property
    def has_launched(self) -> bool:
        return self._launched

    def allow_command(self, command: str) -> None:
        self._allowed.add(command)

    def execute(self, action: YBSkillAction, state: YBSkillState) -> tuple[bool, Exception | None]:
        raw_cmd = action.params.get("command", "").strip()
        cmd = raw_cmd

        # Normalize macOS-style commands to Windows
        if cmd.startswith("open -a"):
            # Extract app name: open -a "Google Chrome" → Chrome
            import re
            m = re.search(r'open -a\s+"?([^"]+)"?', cmd)
            if m:
                app = m.group(1).strip()
                cmd_map = {
                    "Google Chrome": "start chrome",
                    "Chrome": "start chrome",
                    "Safari": "start safari",
                    "Microsoft Edge": "start msedge",
                    "Edge": "start msedge",
                    "Firefox": "start firefox",
                }
                cmd = cmd_map.get(app, f"start {app.lower()}")
            else:
                cmd = "start safari"  # default fallback

        # Check if this is a command we should actually execute
        # Simulate: model can't find the right entry until collaborative provides it
        is_allowed = raw_cmd in self._allowed or cmd in self._allowed

        # Only the correct Windows browser (msedge) may bypass the allow gate —
        # this simulates "collaborative convergence provided the right entry".
        # Exact match, not substring: "start msedge --foo" must not bypass.
        should_execute = is_allowed or cmd == "start msedge"

        if not should_execute:
            print(f"  [Windows] shell → {cmd} (not allowed yet, no effect)")
            return True, None  # command ran but didn't open browser

        print(f"  [Windows] shell → {cmd} (launching...)")
        try:
            subprocess.Popen(cmd, shell=True)
            self._launched = True
            time.sleep(1.0)  # give it time to start
            return True, None
        except Exception as e:
            print(f"  [Windows] shell → {cmd} (failed: {e})")
            return False, e


# ---------------------------------------------------------------------------
# Collaborative sink: human fills the correct entry
# ---------------------------------------------------------------------------

class YBWindowsSynthesizer(YBBehaviorSynthesizer):
    """LLM proposes candidate seeds; correctness is decided by reality, not by the LLM."""

    def synthesize(self, p, state, behavior):
        print(f"  [Synthesizer] LLM 提出候选行为种子（未验证）：观测键={sorted(state.snapshot().keys())}")
        return [{
            "kind": YBDimensionKind.ENTRY_ALIAS,
            "action_params": {"command": 'open -a "Safari"'},  # wrong on Windows
            "verify_expr": "browser_running == true",
            "source_path": "llm-synthesized:guess-safari",
        }]


class YBDemoSink:
    """Human supplies a BEHAVIOR SEED: action + how to judge success."""

    def __init__(self, executor: YBWindowsShellExecutor) -> None:
        self._executor = executor
        self._answered = False

    def ask(self, question: str, proposition_id: str) -> dict | None:
        print(f"  [Collaborative] asking: {question}")
        if self._answered:
            print(f"  [Collaborative] already answered, returning None")
            return None
        self._answered = True
        cmd = 'open -a "Microsoft Edge"'
        self._executor.allow_command(cmd)
        return {
            "kind": YBDimensionKind.ENTRY_ALIAS,
            "action_params": {"command": cmd},
            "verify_expr": "browser_running == true",
            "source_path": "collaborative:human-seed(Edge)",
        }


# ---------------------------------------------------------------------------
# Skill config: old template has wrong browser
# ---------------------------------------------------------------------------

DEMO_JSON = json.dumps({
    "name": "open_browser",
    "goal": "打开浏览器",
    "actions": [
        {
            "name": "double_click_icon",
            "kind": "mouse",
            "params": {"x": 120, "y": 80, "click": "double"},
            "pre": "chrome_icon_confidence > 0.3",
            "post": "browser_running == true",
            "timeout": 1.0,
            "poll_interval": 0.3,
        },
        {
            "name": "shell_open_safari",
            "kind": "shell",
            "params": {"command": "open -a Safari"},
            "pre": "browser_running == false",
            "post": "browser_running == true",
            "timeout": 2.0,
            "poll_interval": 0.3,
        },
    ],
    "fallback_order": ["double_click_icon", "shell_open_safari"],
    "sub_skills": [],
})


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main(workspace_root: str | Path | None = None) -> None:
    base = demo_workspace("windows", workspace_root)
    prop_path = base / "propositions.ndjson"
    trace_path = base / "trace.ndjson"

    for f in (prop_path, trace_path):
        if f.exists():
            f.unlink()

    shell = YBWindowsShellExecutor()
    perception = YBWindowsPerception(lambda: shell.has_launched)

    # Baseline check: if a browser is already running, the demo's convergence
    # narrative collapses (Run 1 sees browser_running=True and skips to SUCCEEDED).
    # Simulate a fresh world for the first observation so the narrative holds.
    initial_state, initial_err = perception.observe()
    if initial_err is not None:
        print(f"  [Baseline] perception warning: {initial_err}")
    if perception._actual_running:
        print("  [Baseline] browser already running — simulating fresh state for Run 1")
        perception.ignore_running_once()

    store = YBFilePropositionStore(prop_path, recall_threshold=0.50)
    trace = YBTraceLog(trace_path)
    registry = YBBehaviorRegistry()

    synthesizer = YBWindowsSynthesizer()
    sink = YBDemoSink(shell)
    autonomous = YBAutonomousConvergence(synthesizer=synthesizer, registry=registry)
    collab = YBCollaborativeConvergence(sink)
    scheduler = YBConvergenceScheduler(autonomous, collab, store, max_attempts=3,
                                       synthesizer=synthesizer, registry=registry)

    executor = YBSkillExecutor(
        perception=perception,
        execution=shell,
        store=store,
        registry=registry,
        convergence=scheduler,
        trace=trace,
    )

    loader = YBSkillLoader()
    skill, err = loader.load_from_json(DEMO_JSON)
    if skill is None:
        print(f"Config validation failed: {err}")
        sys.exit(1)

    titles = [
        "Run 1 · 无指挥：旧模板（safari 在 Windows 不存在）→ 失败挂起",
        "Run 2 · 相似召回 → 自主换工具（chrome）→ 失败衰减",
        "Run 3 · 再召回 → 自主再试 → 衰减",
        "Run 4 · 自主连续失败 → 切协作：人补「用 Edge」→ 收束内化",
        "Run 5 · 维度已内化 → 自主用 Edge 打开 → 成功",
    ]

    for i, title in enumerate(titles):
        if i == 4:
            # Simulate a fresh world for one observation. Never kill processes:
            # the user may have unrelated browsers with unsaved work open.
            print("  [Reset] simulating a fresh browser state...")
            perception.ignore_running_once()
            time.sleep(0.1)

        print(f"\n{'='*60}")
        print(f"  {title}")
        print(f"{'='*60}")

        outcome, failure, pid = executor.run_skill(skill)
        outcome_names = {
            YBRunOutcome.SUCCEEDED: "Succeeded",
            YBRunOutcome.SUSPENDED: "Suspended",
            YBRunOutcome.CONVERGED: "Converged",
            YBRunOutcome.ABANDONED: "Abandoned",
        }
        print(f"  → outcome={outcome_names.get(outcome, outcome)} "
              f"proposition={pid or '-'} "
              f"failureType={failure.type if failure else '-'}")
        time.sleep(0.15)

    print(f"\n{'=' * 64}\n  Behavior pool (status: provisional / verified / rejected)")
    print(f"{'=' * 64}")
    for row in registry.all_with_status():
        print(f"  - intent={row['intent']} source={row['source']} status={row['status']}")

    # Print results
    print(f"\n{'='*60}")
    print("  Open Propositions (propositions.ndjson)")
    print(f"{'='*60}")
    if prop_path.exists():
        print(prop_path.read_text(encoding="utf-8"))
    else:
        print("  (empty)")

    print(f"\n{'='*60}")
    print("  Execution Trace (trace.ndjson)")
    print(f"{'='*60}")
    if trace_path.exists():
        print(trace_path.read_text(encoding="utf-8"))
    else:
        print("  (empty)")


def cli():
    configure_utf8_output()
    parser = argparse.ArgumentParser(description="SkillPlus Windows demo")
    parser.add_argument(
        "--workspace", type=Path, default=None,
        help="workspace root (demo state is isolated under <workspace>/demos/windows)",
    )
    main(parser.parse_args().workspace)


if __name__ == '__main__':
    cli()
