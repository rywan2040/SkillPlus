"""
完整流程演示：话题 = 将服务发布到目标环境。

skill（skills/deploy_service.json）提供启动素材（第 0 代行为的数据）。
真正的部署方式由行为模块在环境交互中收敛出来，并按环境长成分支：
  - staging：LLM 猜一个命令 -> provisional -> 现实检验失败 -> rejected
              -> 人补正确命令 -> verified -> 收束内化
  - prod：   在"发布服务"这一行为上长出新分支（滚动发布），验证通过
  - 复用：   同一环境再次发布，policy 直接命中 verified 分支，不再问人

Usage: python demo_deploy.py
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from ybkit import (
    YBActionKind, YBRunOutcome, YBDimensionKind,
    YBSkillState, YBSkillAction, YBSkill, YBSkillLoader,
    YBPerception, YBActionExecution, YBClarificationSink,
    YBFilePropositionStore, YBTraceLog, YBBehaviorRegistry,
    YBAutonomousConvergence, YBCollaborativeConvergence, YBConvergenceScheduler,
    YBBehaviorSynthesizer, YBBehaviorStatus, YBSkillExecutor, YBContextFingerprint,
    configure_utf8_output,
)

WORKSPACE = Path("workspace")

# 各环境"真正有效"的部署命令——模拟现实：旧模板命令不健康，需收敛出正确方式
CORRECT = {
    "staging": "deploy svc --env staging --tag=latest",
    "prod": "deploy svc --env prod --rolling --canary=10%",
}


class DeployWorld:
    """模拟部署世界：记录每个环境当前是否健康、用了什么命令。"""

    def __init__(self) -> None:
        self.env = "staging"
        self.healthy: dict[str, bool] = {"staging": False, "prod": False}
        self.last_cmd: dict[str, str] = {}


class DeployPerception(YBPerception):
    def __init__(self, world: DeployWorld) -> None:
        self._world = world

    def observe(self) -> tuple[YBSkillState, Exception | None]:
        s = YBSkillState()
        s._values["target_env"] = self._world.env
        s.set_bool("deploy_healthy", self._world.healthy.get(self._world.env, False))
        s.set_number("env_profile", 1 if self._world.env == "staging" else 2)
        return s, None


class DeployExecution(YBActionExecution):
    """执行部署命令：只有该环境的正确命令才让服务变健康。"""

    def __init__(self, world: DeployWorld) -> None:
        self._world = world

    def execute(self, action: YBSkillAction, state: YBSkillState) -> tuple[bool, Exception | None]:
        cmd = action.params.get("command", "")
        env = self._world.env
        self._world.last_cmd[env] = cmd
        works = cmd == CORRECT[env]
        self._world.healthy[env] = works
        print(f"  [Deploy] env={env} cmd='{cmd}' -> "
              f"{'healthy' if works else 'deployed but UNHEALTHY'}")
        return True, None  # 命令执行成功；是否达标由 post 判据 deploy_healthy 决定


class DeploySynthesizer(YBBehaviorSynthesizer):
    """LLM 提出部署命令种子。它不知道哪个命令对，只是按常识猜。"""

    def __init__(self, world: DeployWorld) -> None:
        self._world = world

    def synthesize(self, p, state, behavior):
        env = self._world.env
        # LLM 的猜测：尝试一个新命令，但它并不正确（合成 ≠ 正确）
        if env == "staging":
            guess = "deploy svc --env staging --tag=v1"  # tag 版本不对，staging 不健康
        else:
            guess = "deploy svc --env prod --force"  # prod 上 --force 不是滚动发布，不健康
        print(f"  [Synthesizer] LLM 猜测部署命令（未验证）: '{guess}'")
        return [{
            "kind": YBDimensionKind.ENTRY_ALIAS,
            "action_params": {"command": guess},
            "verify_expr": "deploy_healthy == true",
            "env_guard": f"target_env == '{env}'",
            "source_path": f"llm-guess:{env}",
        }]


class DeploySink(YBClarificationSink):
    """人/运维补正确答案——按当前环境给出可用的部署命令。"""

    def __init__(self, world: DeployWorld) -> None:
        self._world = world

    def ask(self, question: str, proposition_id: str):
        env = self._world.env
        cmd = CORRECT[env]
        print(f"  [协作] 运维补正确命令(env={env}): '{cmd}'")
        return {
            "kind": YBDimensionKind.ENTRY_ALIAS,
            "action_params": {"command": cmd},
            "verify_expr": "deploy_healthy == true",
            "env_guard": f"target_env == '{env}'",
            "source_path": f"human:{env}-deploy",
        }


def build_executor(world: DeployWorld, registry: YBBehaviorRegistry,
                   store: YBFilePropositionStore, trace: YBTraceLog,
                   collab: bool = True) -> YBSkillExecutor:
    perception = DeployPerception(world)
    execution = DeployExecution(world)
    syn = DeploySynthesizer(world)
    sink = DeploySink(world)
    scheduler = YBConvergenceScheduler(
        YBAutonomousConvergence(synthesizer=syn, registry=registry),
        YBCollaborativeConvergence(sink) if collab else YBCollaborativeConvergence(_NullSink()),
        store, max_attempts=5, synthesizer=syn, registry=registry,
    )
    return YBSkillExecutor(perception, execution, store, registry, scheduler, trace)


class _NullSink(YBClarificationSink):
    def ask(self, question: str, proposition_id: str):
        return None


def load_skill() -> YBSkill:
    """skill 作为启动素材，由 loader 从 JSON 加载并校验。"""
    data = (Path(__file__).resolve().parents[2] / "skills" / "deploy_service.json").read_text(encoding="utf-8")
    loader = YBSkillLoader()
    skill, err = loader.load_from_json(data)
    if skill is None:
        print(f"skill 加载失败: {err}")
        sys.exit(1)
    print(f"[启动素材] 已加载 skill: {skill.name} / goal={skill.goal} / "
          f"actions={len(skill.actions)}")
    return skill


def show_behavior(registry: YBBehaviorRegistry, goal: str) -> None:
    verified = registry.behaviors_for_fingerprint(YBContextFingerprint(goal, {}))
    for b in verified:
        print(f"  行为「{b.intent}」status={b.status} 分支数={len(getattr(b, 'branches', []))}")
        for br in b.branches:
            print(f"    - {br.name}: env_guard={br.env_guard.expression} "
                  f"cmd={br.action.params.get('command')} status={br.status}")


def main() -> None:
    WORKSPACE.mkdir(exist_ok=True)
    # 干净重跑：清除上一轮的命题与轨迹
    for f in ("deploy_prop.ndjson", "deploy_trace.ndjson"):
        p = WORKSPACE / f
        if p.exists():
            p.unlink()
    skill = load_skill()

    # 单一 registry 贯穿两个环境：同一行为(intent)累积不同环境的分支
    registry = YBBehaviorRegistry()
    store = YBFilePropositionStore(WORKSPACE / "deploy_prop.ndjson")
    trace = YBTraceLog(WORKSPACE / "deploy_trace.ndjson")

    # ---- staging：首次失败 -> 召回 -> 合成被驳回 -> 人补收束 -> 复用 ----
    print("\n" + "=" * 64)
    print("  阶段一：staging 环境 —— 完整 5 步收敛")
    print("=" * 64)
    world = DeployWorld()
    world.env = "staging"
    ex = build_executor(world, registry, store, trace)
    steps = ["无指挥·旧模板失败挂起", "召回·LLM合成被驳回", "再召回·继续衰减",
             "连续失败·切协作补正确命令", "复用·verified分支直接成功"]
    for i, label in enumerate(steps):
        if i == 4:  # 重置世界，验证是内化行为真的生效
            world.healthy["staging"] = False
        print(f"\n--- 第{i+1}次 · {label} ---")
        outcome, _f, _p = ex.run_skill(skill)
        print(f"  => outcome={outcome}")
    show_behavior(registry, skill.goal)

    # ---- prod：在既有行为上长出新分支（不同环境的不同流程） ----
    print("\n" + "=" * 64)
    print("  阶段二：prod 环境 —— 在原有行为上长出新分支")
    print("=" * 64)
    world2 = DeployWorld()
    world2.env = "prod"
    ex2 = build_executor(world2, registry, store, trace)
    # 停滞计数下，feedback 在分支注册/驳回后不再增长，停滞计数每轮 +1。
    # 因此需要 6 次运行：挂起 → 2 轮自主(有反馈) → 2 轮停滞 → 第 5 次切协作 → 第 6 次复用。
    for i in range(6):
        label = ["首次·旧模板不适用→挂起",
                 "召回·LLM合成→长新分支被驳回",
                 "再召回·继续衰减",
                 "停滞1·仍给自主机会",
                 "停滞2·切协作·人补滚动发布命令→verified",
                 "复用·verified分支直接成功"][i]
        print(f"\n--- 第{i+1}次 · {label} ---")
        outcome, _f, _p = ex2.run_skill(skill)
        print(f"  => outcome={outcome}")
    show_behavior(registry, skill.goal)

    # ---- 复用 prod：直接命中 prod 分支 ----
    print("\n" + "=" * 64)
    print("  阶段三：prod 再次发布 —— 直接命中已验证分支")
    print("=" * 64)
    world2.healthy["prod"] = False  # 重置
    outcome, _f, _p = ex2.run_skill(skill)
    print(f"  => outcome={outcome}")

    print("\n" + "#" * 64)
    print("  结论：skill 只是启动素材；发布方式由行为模块在交互中收敛，")
    print("  并按环境长成分支。下次同类任务直接导向 verified 分支，不再问人。")
    print("#" * 64)


def cli():
    configure_utf8_output()
    main()


if __name__ == '__main__':
    cli()
