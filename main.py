"""
Demo: 5-run lifecycle of the Skill+Proposition convergence framework.

Run 1: No指挥 — old action templates only → all post-conditions fail → suspend
Run 2: Similar recall → autonomous convergence fails → confidence decay
Run 3: Recall again → autonomous convergence fails again → more decay
Run 4: Autonomous fails ≥2 → force collaborative → human fills entry alias → converge
Run 5: Dimension internalized → autonomous candidate generated → succeed

Usage: python main.py
"""

import json
import os
import sys
import time
from pathlib import Path

# Ensure ybkit is importable
sys.path.insert(0, str(Path(__file__).parent))
from ybkit import (
    YBActionKind, YBRunOutcome, YBDimensionKind, YBSkillErrorType,
    YBSkillState, YBPoint, YBSkillAction, YBSkill, YBSkillLoader,
    YBScreenshotPerception, YBProcessPerception, YBCompositePerception,
    YBMouseActionExecution, YBShellActionExecution,
    YBFilePropositionStore, YBTraceLog, YBDimensionRegistry,
    YBAutonomousConvergence, YBCollaborativeConvergence, YBConvergenceScheduler,
    YBSkillExecutor,
)

# ---------------------------------------------------------------------------
# Demo "world"
# ---------------------------------------------------------------------------

class YBWorld:
    def __init__(self) -> None:
        self.browser_running = False


class YBScriptedPerception:
    """Perception that reads the demo world directly (process query substitute)."""

    def __init__(self, world: YBWorld) -> None:
        self._world = world

    def observe(self) -> tuple[YBSkillState, Exception | None]:
        s = YBSkillState()
        s.set_bool("browser_running", self._world.browser_running)
        return s, None


class YBWorldShellExecutor:
    """Shell executor where only 'allowed' commands actually change the world.

    Simulates: the model can't sample the entry point; only when a human
    (or collaborative sink) provides the command does it take effect.
    """

    def __init__(self, world: YBWorld) -> None:
        self._world = world
        self._allowed: set[str] = set()

    def allow_command(self, command: str) -> None:
        self._allowed.add(command)

    def execute(self, action: YBSkillAction, state: YBSkillState) -> tuple[bool, Exception | None]:
        cmd = action.params.get("command", "")
        effective = cmd in self._allowed
        print(f"  [World] shell → {cmd} {'(effective)' if effective else '(no entry observed, no effect)'}")
        if effective:
            self._world.browser_running = True
        return True, None  # command executed; whether goal met is judged by post-condition polling


class YBDemoSink:
    """Collaborative sink: not a judge, just fills one variable the model can't observe."""

    def __init__(self, executor: YBWorldShellExecutor) -> None:
        self._executor = executor

    def ask(self, question: str, proposition_id: str) -> tuple[str | None, YBDimensionKind]:
        print(f"  [Collaborative] asking: {question}")
        cmd = 'open -a "Google Chrome"'
        self._executor.allow_command(cmd)
        return cmd, YBDimensionKind.ENTRY_ALIAS


# ---------------------------------------------------------------------------
# Skill config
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
            "timeout": 0.8,
            "poll_interval": 0.2,
        },
        {
            "name": "shell_open_default",
            "kind": "shell",
            "params": {"command": "open -a Safari"},
            "pre": "browser_running == false",
            "post": "browser_running == true",
            "timeout": 0.8,
            "poll_interval": 0.2,
        },
    ],
    "fallback_order": ["double_click_icon", "shell_open_default"],
    "sub_skills": [],
})


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    base = Path("/data/workspace") if os.path.isdir("/data/workspace") else Path("workspace")
    base.mkdir(parents=True, exist_ok=True)
    prop_path = base / "propositions.ndjson"
    trace_path = base / "trace.ndjson"

    # Clean slate
    for f in (prop_path, trace_path):
        if f.exists():
            f.unlink()

    world = YBWorld()

    # Perception = process query + screenshot recognition (B-layer substitute)
    proc = YBScriptedPerception(world)
    shot = YBScreenshotPerception(_make_shot_state)
    perception = YBCompositePerception([proc, shot])

    shell = YBWorldShellExecutor(world)

    store = YBFilePropositionStore(prop_path, recall_threshold=0.50)
    trace = YBTraceLog(trace_path)
    registry = YBDimensionRegistry()

    sink = YBDemoSink(shell)
    autonomous = YBAutonomousConvergence()
    collab = YBCollaborativeConvergence(sink)
    scheduler = YBConvergenceScheduler(autonomous, collab, store, max_attempts=3)

    executor = YBSkillExecutor(
        perception=perception,
        execution=shell,
        store=store,
        registry=registry,
        convergence=scheduler,
        trace=trace,
    )

    known_keys = {"browser_running", "chrome_icon_confidence", "chrome_icon_anchor"}
    loader = YBSkillLoader(known_keys)
    skill, err = loader.load_from_json(DEMO_JSON)
    if skill is None:
        print(f"Config validation failed: {err}")
        sys.exit(1)

    titles = [
        "Run 1 · No指挥 (finding path on old map)",
        "Run 2 · Similar recall → autonomous convergence",
        "Run 3 · Recall again → autonomous convergence (confidence decay)",
        "Run 4 · Autonomous fails ≥2 → switch to collaborative, fill dimension",
        "Run 5 · Dimension internalized → autonomous success",
    ]

    for i, title in enumerate(titles):
        if i == 4:
            world.browser_running = False  # reset world, verify internalized action really opens it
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


def _make_shot_state() -> YBSkillState:
    """Screenshot recognizer: returns low-confidence chrome icon (hallucination probe)."""
    s = YBSkillState()
    s.set_number("chrome_icon_confidence", 0.40)
    s.set_point("chrome_icon_anchor", YBPoint(120, 80))
    return s


if __name__ == "__main__":
    main()
