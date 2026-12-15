"""
Demo: 6-run lifecycle of the Skill+Proposition convergence framework.

Run 1: No指挥 — old action templates only -> all post-conditions fail -> suspend
Run 2: Similar recall -> synthesizer proposes a seed -> reality rejects it
Run 3: Recall again -> same guess stays rejected -> confidence decay
Run 4: Autonomous still fails -> stagnation keeps climbing
Run 5: Collaborative -> human fills a BEHAVIOR SEED (action + verify)
       -> child behavior spawned -> reality verifies it -> converged
Run 6: World reset; the internalized behavior's policy picks the verified
       branch on its own -> success (no human, no old template)

Usage: python main.py
"""

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from demos._workspace import demo_workspace
from ybkit import (
    YBActionKind, YBRunOutcome, YBDimensionKind, YBSkillErrorType,
    YBSkillState, YBPoint, YBSkillAction, YBSkill, YBSkillLoader,
    YBScreenshotPerception, YBCompositePerception,
    YBFilePropositionStore, YBTraceLog, YBBehaviorRegistry,
    YBAutonomousConvergence, YBCollaborativeConvergence, YBConvergenceScheduler,
    YBBehaviorSynthesizer, YBBehavior, YBBehaviorStatus,
    YBSkillExecutor, YBContextFingerprint, configure_utf8_output,
)


# ---------------------------------------------------------------------------
# Demo "world"
# ---------------------------------------------------------------------------

class YBWorld:
    def __init__(self) -> None:
        self.browser_running = False


class YBScriptedPerception:
    def __init__(self, world: YBWorld) -> None:
        self._world = world

    def observe(self) -> tuple[YBSkillState, Exception | None]:
        s = YBSkillState()
        s.set_bool("browser_running", self._world.browser_running)
        return s, None


class YBWorldShellExecutor:
    """Only commands the human/synthesizer supplied actually change the world."""

    def __init__(self, world: YBWorld) -> None:
        self._world = world
        self._allowed: set[str] = set()

    def allow_command(self, command: str) -> None:
        self._allowed.add(command)

    def execute(self, action: YBSkillAction, state: YBSkillState) -> tuple[bool, Exception | None]:
        cmd = action.params.get("command", "")
        effective = cmd in self._allowed
        print(f"  [World] shell -> {cmd} {'(effective)' if effective else '(no entry observed, no effect)'}")
        if effective:
            self._world.browser_running = True
        return True, None


# ---------------------------------------------------------------------------
# AI model's synthesizer: tries to grow a child behavior on its own.
# In this demo the observation has no entry clue, so it returns None in runs 2/3
# and a human seed is required in run 4. Swap in an LLM implementation here.
# ---------------------------------------------------------------------------

class YBDemoSynthesizer(YBBehaviorSynthesizer):
    """LLM proposes a CANDIDATE SEED; it does not know if it is right.
    The framework compiles it (spawn) into a provisional behavior, then tests
    it against reality. Here the guess is deliberately wrong on early attempts.
    """

    def synthesize(self, p, state, behavior):
        print(f"  [Synthesizer] LLM 提出候选行为种子（未验证）：观测键={sorted(state.snapshot().keys())}")
        # LLM guesses an entry alias. It carries its OWN success criterion —
        # without verify_expr spawn() rejects it as mere data.
        return [{
            "kind": YBDimensionKind.ENTRY_ALIAS,
            "action_params": {"command": 'open -a "Safari"'},  # a plausible but wrong guess
            "verify_expr": "browser_running == true",
            "source_path": "llm-synthesized:guess-safari",
        }]


class YBDemoSink:
    """Human supplies a BEHAVIOR SEED: action + how to judge success."""

    def __init__(self, executor: YBWorldShellExecutor) -> None:
        self._executor = executor

    def ask(self, question: str, proposition_id: str) -> dict:
        print(f"  [Collaborative] asking: {question}")
        cmd = 'open -a "Google Chrome"'
        self._executor.allow_command(cmd)
        return {
            "kind": YBDimensionKind.ENTRY_ALIAS,
            "action_params": {"command": cmd},
            "verify_expr": "browser_running == true",
            "source_path": "collaborative:human-seed(Chrome)",
        }


# ---------------------------------------------------------------------------
# Skill config — data consumed by the base behavior
# ---------------------------------------------------------------------------

DEMO_JSON = json.dumps({
    "name": "open_browser",
    "goal": "打开浏览器",
    "actions": [
        {
            "name": "double_click_icon", "kind": "mouse",
            "params": {"x": 120, "y": 80, "click": "double"},
            "pre": "chrome_icon_confidence > 0.3",
            "post": "browser_running == true", "timeout": 0.8, "poll_interval": 0.2,
        },
        {
            "name": "shell_open_default", "kind": "shell",
            "params": {"command": "open -a Safari"},
            "pre": "browser_running == false",
            "post": "browser_running == true", "timeout": 0.8, "poll_interval": 0.2,
        },
    ],
    "fallback_order": ["double_click_icon", "shell_open_default"],
    "sub_skills": [],
})


def main(workspace_root: str | Path | None = None) -> None:
    base = demo_workspace("main", workspace_root)
    prop_path, trace_path = base / "propositions.ndjson", base / "trace.ndjson"
    for f in (prop_path, trace_path):
        if f.exists():
            f.unlink()

    world = YBWorld()
    perception = YBCompositePerception([
        YBScriptedPerception(world),
        YBScreenshotPerception(_make_shot_state, capture=_scripted_capture),
    ])
    shell = YBWorldShellExecutor(world)

    store = YBFilePropositionStore(prop_path, recall_threshold=0.50)
    trace = YBTraceLog(trace_path)
    registry = YBBehaviorRegistry()

    synthesizer = YBDemoSynthesizer()
    sink = YBDemoSink(shell)
    autonomous = YBAutonomousConvergence(synthesizer=synthesizer, registry=registry)
    scheduler = YBConvergenceScheduler(
        autonomous, YBCollaborativeConvergence(sink), store, max_attempts=3,
        synthesizer=synthesizer, registry=registry,
    )

    executor = YBSkillExecutor(
        perception=perception, execution=shell, store=store,
        registry=registry, convergence=scheduler, trace=trace,
    )

    loader = YBSkillLoader()
    skill, err = loader.load_from_json(DEMO_JSON)
    if skill is None:
        print(f"Config validation failed: {err}")
        sys.exit(1)

    titles = [
        "Run 1 · No指挥 (finding path on old map)",
        "Run 2 · Recall -> LLM synthesizes seed -> provisional rejected by reality",
        "Run 3 · Recall again -> same guess stays rejected, confidence decay",
        "Run 4 · Autonomous still fails -> stagnation keeps climbing",
        "Run 5 · Collaborative -> human seeds correct BEHAVIOR -> verified",
        "Run 6 · World reset -> internalized behavior's policy succeeds on its own",
    ]

    for i, title in enumerate(titles):
        if i >= 4:
            world.browser_running = False
        print(f"\n{'=' * 64}\n  {title}\n{'=' * 64}")
        outcome, failure, pid = executor.run_skill(skill)
        names = {YBRunOutcome.SUCCEEDED: "Succeeded", YBRunOutcome.SUSPENDED: "Suspended",
                 YBRunOutcome.CONVERGED: "Converged", YBRunOutcome.ABANDONED: "Abandoned"}
        print(f"  -> outcome={names.get(outcome, outcome)} proposition={pid or '-'} "
              f"failureType={failure.type if failure else '-'}")
        time.sleep(0.15)

    print(f"\n{'=' * 64}\n  Behavior pool (status: provisional / verified / rejected)")
    print(f"{'=' * 64}")
    for row in registry.all_with_status():
        print(f"  - intent={row['intent']} source={row['source']} status={row['status']}")

    print(f"\n{'=' * 64}\n  Open Propositions\n{'=' * 64}")
    print(prop_path.read_text(encoding="utf-8") if prop_path.exists() else "  (empty)")
    print(f"\n{'=' * 64}\n  Execution Trace\n{'=' * 64}")
    print(trace_path.read_text(encoding="utf-8") if trace_path.exists() else "  (empty)")


def _scripted_capture() -> bytes:
    """There is no real screen in this demo; the frame is scripted, not empty."""
    return b"scripted-frame"


def _make_shot_state(png: bytes) -> YBSkillState:
    s = YBSkillState()
    s.set_number("chrome_icon_confidence", 0.40)
    s.set_point("chrome_icon_anchor", YBPoint(120, 80))
    return s


# ---------------------------------------------------------------------------
# 子模块迭代演示：同一个行为在不同环境下长出不同分支
# ---------------------------------------------------------------------------

class _EnvPerception:
    """Environment-aware perception: reports which machine + login state."""

    def __init__(self, env_code: int, login: "_LoginExecutor | None" = None) -> None:
        self.env_code = env_code
        self._login = login

    def observe(self) -> tuple[YBSkillState, Exception | None]:
        s = YBSkillState()
        s.set_number("env_profile", self.env_code)   # 1=home, 2=office
        logged = self._login.world_logged_in if self._login else False
        s.set_bool("logged_in", logged)
        return s, None


class _LoginExecutor:
    """Each branch's action names a login method; only the matching one works."""

    def __init__(self, env_code: int) -> None:
        self.env_code = env_code
        self.world_logged_in = False

    def execute(self, action: YBSkillAction, state: YBSkillState) -> tuple[bool, Exception | None]:
        method = action.params.get("method")
        correct = (self.env_code == 1 and method == "bitwarden_autofill") or \
                  (self.env_code == 2 and method == "hardware_key")
        print(f"  [Login] env={self.env_code} method={method} "
              f"{'-> works' if correct else '-> not applicable here'}")
        if correct:
            self.world_logged_in = True
        return True, None


class _BranchSynthesizer(YBBehaviorSynthesizer):
    """LLM proposes a login method seed for the current environment."""

    def __init__(self, env_code: int) -> None:
        self.env_code = env_code

    def synthesize(self, p, state, behavior):
        method = "bitwarden_autofill" if self.env_code == 1 else "hardware_key"
        return [{
            "kind": YBDimensionKind.ENTRY_ALIAS,
            "action_params": {"method": method},
            "verify_expr": "logged_in == true",
            "env_guard": f"env_profile == {self.env_code}",
            "source_path": f"login-method-{method}",
            "status": YBBehaviorStatus.PROVISIONAL,
        }]


class _NullSink:
    def ask(self, question: str, proposition_id: str):
        return None


def demo_branching(workspace_root: str | Path | None = None) -> None:
    """Same intent '登录 GitHub' grows one branch per environment.
    Home uses Bitwarden autofill; office uses a hardware key. A SHARED registry
    holds the single behavior so both branches accumulate on it. Next time each
    environment is recognized and directed straight to its own verified branch.
    """
    print(f"\n{'#' * 64}")
    print("  子模块迭代演示：一个行为，两个环境分支")
    print(f"{'#' * 64}")

    from ybkit import YBFilePropositionStore, YBTraceLog

    base = demo_workspace("main/branching", workspace_root)

    # Clean only the branch demo's own state from prior runs.
    for stale in (base / "branch_prop.ndjson", base / "branch_trace.ndjson"):
        if stale.exists():
            stale.unlink()

    base_skill = YBSkill(goal="登录 GitHub", name="login_github")
    store = YBFilePropositionStore(base / "branch_prop.ndjson")
    trace = YBTraceLog(base / "branch_trace.ndjson")
    registry = YBBehaviorRegistry()  # shared across both environments

    def run_in_env(env_code: int, label: str) -> None:
        login = _LoginExecutor(env_code)
        perception = _EnvPerception(env_code, login)
        syn = _BranchSynthesizer(env_code)
        scheduler = YBConvergenceScheduler(
            YBAutonomousConvergence(synthesizer=syn, registry=registry),
            YBCollaborativeConvergence(_NullSink()),
            store, max_attempts=2, synthesizer=syn, registry=registry,
        )
        executor = YBSkillExecutor(perception, login, store, registry, scheduler, trace)
        outcome, _failure, _pid = executor.run_skill(base_skill)
        print(f"  [{label}] outcome={outcome}")

    for env_code, env_name in [(1, "家庭 PC"), (2, "公司 PC")]:
        # Pass 1: no behavior yet -> fails -> suspends an open proposition.
        # Pass 2: similar scenario recalls it -> LLM synthesizes -> branch grows.
        print(f"\n--- 进入环境：{env_name} (env_profile={env_code}) ---")
        run_in_env(env_code, "首次尝试")
        run_in_env(env_code, "召回后收束")

        verified = registry.behaviors_for_fingerprint(
            YBContextFingerprint("登录 GitHub", {})
        )
        for b in verified:
            print(f"  行为「{b.intent}」现有分支：")
            for br in b.branches:
                print(f"    - {br.name}: env_guard={br.env_guard.expression} "
                      f"method={br.action.params.get('method')} status={br.status}")

    # Revisit home: policy should now pick the home branch directly, no re-synthesis.
    print(f"\n--- 再次回到家庭 PC：应直接命中已验证分支 ---")
    run_in_env(1, "复用")

    print("\n  说明：一个行为 intent 下累积两个 env_guard 分支；")
    print("  同类环境到来时 policy() 按 env_guard 直接选中对应 verified 分支，不再问人。")


def cli():
    configure_utf8_output()
    parser = argparse.ArgumentParser(description="SkillPlus convergence lifecycle demo")
    parser.add_argument(
        "--workspace", type=Path, default=None,
        help="workspace root (demo state is isolated under <workspace>/demos/main)",
    )
    args = parser.parse_args()
    main(args.workspace)
    demo_branching(args.workspace)


if __name__ == '__main__':
    cli()
