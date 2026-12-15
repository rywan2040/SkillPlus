"""
冷启动演示：人在场的三种方式，归一到同一条行为模块流程。

  1) 人给 Skill（skills/deploy_service.json），不给指导 -> 直接用
  2) 人给指导（自然语言），不给 Skill -> GuidanceCompiler 先编译成 Skill，再走流程
  3) 两者都给 -> 以 Skill 为主，指导仅记录

三条入口都产出通过 YBSkillLoader 校验的 YBSkill，之后行为模块/命题收敛/
子行为分支迭代完全不变。

Usage: python demo_bootstrap.py
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from ybkit import (
    YBRunOutcome, YBDimensionKind, YBSkillState, YBSkillAction,
    YBPerception, YBActionExecution, YBClarificationSink,
    YBGuidanceCompiler, bootstrap_skill,
    YBFilePropositionStore, YBTraceLog, YBBehaviorRegistry,
    YBAutonomousConvergence, YBCollaborativeConvergence, YBConvergenceScheduler,
    YBBehaviorSynthesizer, YBSkillExecutor, YBContextFingerprint,
    configure_utf8_output,
)

WORKSPACE = Path("workspace")


# ---------------------------------------------------------------------------
# 一个极简领域：启动应用（旧模板命令无效，靠行为收敛出正确命令）
# ---------------------------------------------------------------------------

class AppWorld:
    def __init__(self) -> None:
        self.running = False
        self.last_cmd = ""


class AppPerception(YBPerception):
    def __init__(self, w: AppWorld) -> None:
        self._w = w

    def observe(self) -> tuple[YBSkillState, Exception | None]:
        s = YBSkillState()
        s.set_bool("app_running", self._w.running)
        s._values["app_env"] = "office"
        return s, None


class AppExecution(YBActionExecution):
    def __init__(self, w: AppWorld) -> None:
        self._w = w

    def execute(self, action: YBSkillAction, state: YBSkillState):
        cmd = action.params.get("command", "")
        self._w.last_cmd = cmd
        self._w.running = (cmd == "launch app --profile=office")
        print(f"  [执行] cmd='{cmd}' -> {'running' if self._w.running else 'no effect'}")
        return True, None


class AppSynthesizer(YBBehaviorSynthesizer):
    def synthesize(self, p, state, behavior):
        guess = "open app"  # LLM 的常识猜测，错误
        print(f"  [Synthesizer] LLM 猜测（未验证）: '{guess}'")
        return [{
            "kind": YBDimensionKind.ENTRY_ALIAS,
            "action_params": {"command": guess},
            "verify_expr": "app_running == true",
            "env_guard": "app_env == 'office'",
            "source_path": "llm-guess:open-app",
        }]


class AppSink(YBClarificationSink):
    def ask(self, question: str, proposition_id: str):
        cmd = "launch app --profile=office"
        print(f"  [协作] 人补正确命令: '{cmd}'")
        return {
            "kind": YBDimensionKind.ENTRY_ALIAS,
            "action_params": {"command": cmd},
            "verify_expr": "app_running == true",
            "env_guard": "app_env == 'office'",
            "source_path": "human:launch-office",
        }


class AppGuidanceCompiler(YBGuidanceCompiler):
    """模拟 LLM：把人的自然语言指导编译成 skill JSON。
    真实实现里这里接 LLM function calling；产物照样过 YBSkillLoader 校验。
    """

    def compile(self, guidance: str, known_state_keys=None) -> str:
        print(f"  [Compiler] 读指导 -> 编译 skill 草稿")
        draft = {
            "name": "launch_app",
            "goal": "启动应用",
            "actions": [{
                "name": "launch_default",
                "kind": "shell",
                "params": {"command": "open app"},  # 从指导里抽出的旧方式
                "pre": "true",
                "post": "app_running == true",
                "timeout": 0.8,
                "poll_interval": 0.2,
            }],
            "fallback_order": ["launch_default"],
            "sub_skills": [],
        }
        return json.dumps(draft, ensure_ascii=False)


OLD_SKILL = json.dumps({
    "name": "launch_app",
    "goal": "启动应用",
    "actions": [{
        "name": "launch_default", "kind": "shell",
        "params": {"command": "open app"},
        "pre": "true", "post": "app_running == true",
        "timeout": 0.8, "poll_interval": 0.2,
    }],
    "fallback_order": ["launch_default"],
    "sub_skills": [],
}, ensure_ascii=False)

GUIDANCE = "我要在办公环境启动那个应用，双击图标或者命令行都行，启动后界面要出来才算成功。"


def run_pipeline(skill, label: str) -> str:
    """统一的后续流程：观测→召回→收束→内化→复用，与人的介入方式无关。"""
    # Clean stale state from prior runs so reruns don't recall old propositions.
    for stale in (WORKSPACE / f"boot_{label}.ndjson", WORKSPACE / f"boot_trace_{label}.ndjson"):
        if stale.exists():
            stale.unlink()
    store = YBFilePropositionStore(WORKSPACE / f"boot_{label}.ndjson")
    trace = YBTraceLog(WORKSPACE / f"boot_trace_{label}.ndjson")
    registry = YBBehaviorRegistry()
    world = AppWorld()
    syn = AppSynthesizer()
    scheduler = YBConvergenceScheduler(
        YBAutonomousConvergence(synthesizer=syn, registry=registry),
        YBCollaborativeConvergence(AppSink()),
        store, max_attempts=3, synthesizer=syn, registry=registry,
    )
    ex = YBSkillExecutor(AppPerception(world), AppExecution(world),
                         store, registry, scheduler, trace)
    outcomes = []
    for i in range(6):
        if i >= 4:
            world.running = False  # 重置，验证内化行为能否自己命中
        outcome, _f, _p = ex.run_skill(skill)
        outcomes.append(outcome)
    return " -> ".join(outcomes)


def main() -> None:
    WORKSPACE.mkdir(exist_ok=True)
    compiler = AppGuidanceCompiler()

    print("=" * 64)
    print("  三种人在场方式 -> 统一的 YBSkill -> 同一条行为模块流程")
    print("=" * 64)

    cases = [
        ("1-只给skill", {"skill_json": OLD_SKILL}),
        ("2-只给指导", {"guidance": GUIDANCE, "compiler": compiler}),
        ("3-两者都给", {"skill_json": OLD_SKILL, "guidance": GUIDANCE, "compiler": compiler}),
    ]

    for label, kwargs in cases:
        print(f"\n--- {label} ---")
        skill, err, source = bootstrap_skill(**kwargs)
        if skill is None:
            print(f"  bootstrap 失败: {err}")
            continue
        print(f"  入口归一: source={source} name={skill.name} goal={skill.goal} "
              f"actions={len(skill.actions)}")
        result = run_pipeline(skill, label)
        print(f"  流程结果（实际逐轮 outcome）: {result}")

    print("\n" + "#" * 64)
    print("  结论：三种介入方式都先归一到通过校验的 YBSkill；")
    print("  后续行为模块的收敛/内化/分支完全共用，人的介入方式不影响流程。")
    print("#" * 64)


def cli():
    configure_utf8_output()
    main()


if __name__ == '__main__':
    cli()
