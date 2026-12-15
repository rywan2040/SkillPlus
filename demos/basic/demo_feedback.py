"""
反馈通道对比：猜想 + 实证  vs  盲目试错

同一个世界、同一组候选命令、同一个正确答案（排在候选最后）。
唯一变量：synthesize 是否消费上一轮被现实驳回的假设（feedback）。

  BlindSynthesizer     —— 三参数旧签名，看不到 feedback，永远重复同一个错误猜测 -> 卡住
  FeedbackSynthesizer  —— 四参数新签名，读 feedback.rejected_commands() 排除已驳回方向 -> 收敛

Usage: python demo_feedback.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from ybkit import (
    YBBehaviorSynthesizer, YBSkillBehavior, YBAutonomousConvergence,
    YBSkillState, YBSkillAction, YBSkill, YBPerception, YBActionExecution,
    YBContextFingerprint, YBOpenProposition, YBDimensionKind,
    YBSynthesisFeedback, YBFeedbackItem, configure_utf8_output,
)

CORRECT = "start svc --mode=daemon"
GUESSES = ["start svc --force", "start svc --bg", CORRECT]


class ServiceWorld:
    def __init__(self, correct: str) -> None:
        self.healthy = False
        self.correct = correct
        self.last_cmd = ""


class ServicePerception(YBPerception):
    def __init__(self, w: ServiceWorld) -> None:
        self._w = w

    def observe(self) -> tuple[YBSkillState, Exception | None]:
        s = YBSkillState()
        s.set_bool("svc_healthy", self._w.healthy)
        s._values["env_tag"] = "A"
        return s, None


class ServiceExecution(YBActionExecution):
    def __init__(self, w: ServiceWorld) -> None:
        self._w = w

    def execute(self, action: YBSkillAction, state: YBSkillState):
        cmd = action.params.get("command", "")
        self._w.last_cmd = cmd
        self._w.healthy = (cmd == self._w.correct)
        print(f"    [执行] '{cmd}' -> {'healthy' if self._w.healthy else 'unhealthy'}")
        return True, None


class BlindSynthesizer(YBBehaviorSynthesizer):
    """旧三参数签名：拿不到 feedback，每次重复同一个错误猜测。"""

    def synthesize(self, p, state, behavior):
        guess = GUESSES[0]  # 永远给第一个（错误）答案——因为它不知道那个已被驳回
        print(f"    [盲猜 synthesize] 仍提议 '{guess}'（看不到实证反馈）")
        return [{
            "kind": YBDimensionKind.ENTRY_ALIAS,
            "action_params": {"command": guess},
            "verify_expr": "svc_healthy == true",
            "env_guard": "env_tag == 'A'",
            "source_path": f"blind:{guess}",
        }]


class FeedbackSynthesizer(YBBehaviorSynthesizer):
    """四参数签名：消费 feedback，跳过已被现实驳回的方向。"""

    def synthesize(self, p, state, behavior, feedback=None):
        rejected = set(feedback.rejected_commands()) if feedback else set()
        print(f"    [带反馈 synthesize] 已驳回方向: {sorted(rejected) or '无'}")
        # 选择一个尚未被现实驳回的候选——这就是"幻觉被塑形"
        for guess in GUESSES:
            if guess not in rejected:
                print(f"    [带反馈 synthesize] 改提新假设 '{guess}'")
                return [{
                    "kind": YBDimensionKind.ENTRY_ALIAS,
                    "action_params": {"command": guess},
                    "verify_expr": "svc_healthy == true",
                    "env_guard": "env_tag == 'A'",
                    "source_path": f"guided:{guess}",
                }]
        return None


def make_skill() -> YBSkill:
    return YBSkill(
        name="start_service", goal="启动服务",
        actions=[YBSkillAction(
            name="old_template", kind="shell",
            params={"command": "start svc"},
            post_condition=__import__("ybkit").YBCondition("svc_healthy == true"),
            timeout=0.2, poll_interval=0.05,
        )],
        fallback_order=["old_template"],
    )


def run_case(syn: YBBehaviorSynthesizer, label: str, rounds: int = 5):
    print("\n" + "=" * 64)
    print(f"  {label}")
    print(f"  正确答案（仅世界知道）: '{CORRECT}'")
    print(f"  候选空间: {GUESSES}")
    print("=" * 64)

    world = ServiceWorld(CORRECT)
    perception = ServicePerception(world)
    execution = ServiceExecution(world)
    skill = make_skill()
    base = YBSkillBehavior(skill)

    fp = YBContextFingerprint(skill.goal, {"svc_healthy": False, "env_tag": "A"})
    prop = YBOpenProposition(identifier=f"feedback-{label}", fingerprint=fp)
    auto = YBAutonomousConvergence(synthesizer=syn, registry=None)

    converged_at = None
    for r in range(1, rounds + 1):
        print(f"\n  --- 第 {r} 轮：命题携带 {len(prop.feedback.items)} 条实证反馈 ---")
        ok, path, _child = auto.attempt_converge(prop, execution, perception, base, syn)
        if ok:
            converged_at = r
            print(f"  => 收敛成功（path={path}）")
            break
        print(f"  => 未收敛；本轮新增反馈，累计 {len(prop.feedback.items)} 条")

    print(f"\n  {label} 结果: " + (
        f"第 {converged_at} 轮收敛" if converged_at else f"{rounds} 轮全部失败（卡住）"))
    print("  实证反馈摘要:")
    for line in prop.feedback.summary().splitlines():
        print(f"  {line}")

    # 验证 feedback 随命题序列化往返不丢（跨 run 召回时靠这个带回历史）
    revived = YBOpenProposition.from_dict(prop.to_dict())
    assert len(revived.feedback.items) == len(prop.feedback.items), "feedback 序列化丢失"
    print(f"  序列化往返: {len(revived.feedback.items)} 条反馈完整保留")

    return converged_at


def main() -> None:
    print("#" * 64)
    print("  反馈通道对比：猜想 + 实证（带反馈） vs 盲目试错（无反馈）")
    print("#" * 64)

    blind = run_case(BlindSynthesizer(), "盲猜 Agent（无反馈通道）", rounds=4)
    guided = run_case(FeedbackSynthesizer(), "带反馈 Agent（猜想被实证塑形）", rounds=5)

    print("\n" + "#" * 64)
    print("  结论：")
    print("  - 盲猜 Agent 看不到实证结果，永远重复同一个被驳回的假设 -> 卡死。")
    print("  - 带反馈 Agent 每轮读到 rejected_commands()，排除已知错误方向，")
    print("    逐个逼近，最终命中正确答案 —— 这才是'猜想 + 实证'的螺旋收敛。")
    print("  - feedback 挂在命题上并随 ndjson 持久化，下次召回自动带回历史。")
    if blind is None and guided is not None:
        print(f"  - 实测：盲猜未收敛，带反馈第 {guided} 轮收敛。反馈通道有效。")
    print("#" * 64)


def cli():
    configure_utf8_output()
    main()


if __name__ == '__main__':
    cli()
