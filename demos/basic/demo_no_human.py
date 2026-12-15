"""
人完全不在场：只有 AI模型+ 行为模块，能否正确解决问题？

协作通道关闭（sink 永远返回 None）——正确性只能来自：
  1. 预置 skill 的旧模板（启动素材）
  2. LLM synthesize 候选种子 + 行为模块 spawn 编译
  3. 现实验证 verify()：通过则 verified 内化，失败则 rejected 召回/换种子/长分支
  4. 已内化的 verified 行为下次直接复用

演示两个环境：
  - 环境 A：LLM 的候选集合里最终包含正确答案 -> 靠自己收敛成功
  - 环境 B：LLM 永远猜不出正确答案 -> 诚实 Abandoned（不假装成功）

Usage: python demo_no_human.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from ybkit import (
    YBRunOutcome, YBDimensionKind, YBSkillState, YBSkillAction, YBSkill,
    YBPerception, YBActionExecution, YBClarificationSink,
    YBFilePropositionStore, YBTraceLog, YBBehaviorRegistry,
    YBAutonomousConvergence, YBCollaborativeConvergence, YBConvergenceScheduler,
    YBBehaviorSynthesizer, YBSkillExecutor, YBContextFingerprint,
    configure_utf8_output,
)

WORKSPACE = Path("workspace")


class ServiceWorld:
    def __init__(self, correct_cmd: str) -> None:
        self.healthy = False
        self.correct = correct_cmd
        self.last = ""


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
        self._w.last = cmd
        self._w.healthy = (cmd == self._w.correct)
        print(f"  [执行] '{cmd}' -> {'healthy' if self._w.healthy else 'unhealthy'}")
        return True, None


class NoHumanSink(YBClarificationSink):
    """人不在场：协作通道永远给不出答案。"""

    def ask(self, question: str, proposition_id: str):
        print(f"  [协作] 无人可问（人不在场）")
        return None


class MultipleGuessSynthesizer(YBBehaviorSynthesizer):
    """LLM 按尝试次数给出不同候选——模拟 LLM 逐步逼近正确答案。"""

    def __init__(self, correct: str, guesses: list[str]) -> None:
        self.correct = correct
        self.guesses = guesses
        self.n = 0

    def synthesize(self, p, state, behavior):
        guess = self.guesses[min(self.n, len(self.guesses) - 1)]
        self.n += 1
        print(f"  [Synthesizer] LLM 第{self.n}次候选（未验证）: '{guess}'")
        return [{
            "kind": YBDimensionKind.ENTRY_ALIAS,
            "action_params": {"command": guess},
            "verify_expr": "svc_healthy == true",
            "env_guard": "env_tag == 'A'",
            "source_path": f"llm-guess:{guess}",
        }]


def make_skill() -> YBSkill:
    """预置 skill：一个过时的启动模板。"""
    return YBSkill(
        name="start_service", goal="启动服务",
        actions=[YBSkillAction(
            name="old_template", kind="shell",
            params={"command": "start svc"}, pre_condition=__import__("ybkit").YBCondition("true"),
            post_condition=__import__("ybkit").YBCondition("svc_healthy == true"),
            timeout=0.3, poll_interval=0.1,
        )],
        fallback_order=["old_template"],
    )


def run_case(label: str, correct: str, guesses: list[str], runs: int = 8):
    print("\n" + "=" * 64)
    print(f"  {label}")
    print(f"  正确答案（仅世界知道）: '{correct}'")
    print(f"  LLM 候选序列: {guesses}")
    print("=" * 64)

    WORKSPACE.mkdir(exist_ok=True)
    tag = "A" if "逼近" in label else "B"
    for f in (f"nohum_prop_{tag}.ndjson", f"nohum_trace_{tag}.ndjson"):
        p = WORKSPACE / f
        if p.exists():
            p.unlink()

    world = ServiceWorld(correct)
    store = YBFilePropositionStore(WORKSPACE / f"nohum_prop_{tag}.ndjson")
    trace = YBTraceLog(WORKSPACE / f"nohum_trace_{tag}.ndjson")
    registry = YBBehaviorRegistry()
    syn = MultipleGuessSynthesizer(correct, guesses)
    scheduler = YBConvergenceScheduler(
        YBAutonomousConvergence(synthesizer=syn, registry=registry),
        YBCollaborativeConvergence(NoHumanSink()),
        store, max_attempts=5, synthesizer=syn, registry=registry,
    )
    ex = YBSkillExecutor(ServicePerception(world), ServiceExecution(world),
                         store, registry, scheduler, trace)

    skill = make_skill()
    outcomes = []
    for i in range(runs):
        if i == runs - 1:
            world.healthy = False  # 最后重置，验证复用
        outcome, _f, _p = ex.run_skill(skill)
        short = {YBRunOutcome.SUCCEEDED: "OK", YBRunOutcome.CONVERGED: "CV",
                 YBRunOutcome.SUSPENDED: "SP", YBRunOutcome.ABANDONED: "AB"}
        outcomes.append(short.get(outcome, outcome))
    print(f"\n  流程: {' -> '.join(outcomes)}  (OK=成功 CV=收束 SP=挂起 AB=放弃)")

    verified = registry.behaviors_for_fingerprint(YBContextFingerprint("启动服务", {}))
    print(f"  内化的 verified 行为: {len(verified)}")
    for b in verified:
        for br in b.branches:
            print(f"    - {br.name}: cmd={br.action.params.get('command')} status={br.status}")
    return outcomes


def run_guardrail_case():
    """环境 C：执行护栏 — blind agent 对挂起命令烧 N 分钟 → 护栏注入后收敛.

    事故还原：Agent 调 curl 打 SSE 端点忘设 -m，挂 3 分钟。
    护栏契约：每个外部命令必须携带超时（默认 10s）；缺失即 verify 失败。
    """
    print("\n" + "=" * 64)
    print("  环境 C · 执行护栏：无超时命令被拒 → Agent 换正确命令收敛")
    print("=" * 64)

    WORKSPACE.mkdir(exist_ok=True)
    for f in ("nohum_prop_C.ndjson", "nohum_trace_C.ndjson"):
        p = WORKSPACE / f
        if p.exists():
            p.unlink()

    world = ServiceWorld(correct_cmd="start svc --mode=daemon")
    store = YBFilePropositionStore(WORKSPACE / "nohum_prop_C.ndjson")
    trace = YBTraceLog(WORKSPACE / "nohum_trace_C.ndjson")
    registry = YBBehaviorRegistry()

    # Synthesizer that first proposes a hanging command (no timeout),
    # then after rejection proposes the correct one.
    class GuardrailSynthesizer(YBBehaviorSynthesizer):
        def __init__(self):
            self.n = 0

        def synthesize(self, p, state, behavior, feedback=None):
            self.n += 1
            if self.n == 1:
                # First guess: a command that would hang without timeout guard
                print("    [Synthesizer] 提议挂起命令 'curl -N http://slow/stream'（无超时）")
                return [{
                    "kind": YBDimensionKind.ENTRY_ALIAS,
                    "action_params": {"command": "curl -N http://slow/stream"},
                    "verify_expr": "svc_healthy == true",
                    "env_guard": "env_tag == 'A'",
                    "source_path": "llm:hanging-curl",
                }]
            # After rejection, propose correct command
            print("    [Synthesizer] 护栏拒绝后提议正确命令 'start svc --mode=daemon'")
            return [{
                "kind": YBDimensionKind.ENTRY_ALIAS,
                "action_params": {"command": "start svc --mode=daemon"},
                "verify_expr": "svc_healthy == true",
                "env_guard": "env_tag == 'A'",
                "source_path": "llm:correct-cmd",
            }]

    syn = GuardrailSynthesizer()
    scheduler = YBConvergenceScheduler(
        YBAutonomousConvergence(synthesizer=syn, registry=registry),
        YBCollaborativeConvergence(NoHumanSink()),
        store, max_attempts=5, synthesizer=syn, registry=registry,
    )

    # Use the generic CLI adapter with a strict timeout contract.
    from converter.generic_cli_adapter import build_cli_json_adapter
    adapter_spec = {
        "kind": "cli_json",
        "observe_command": ["demo", "status"],
        "state_map": {"svc_healthy": {"path": "$.healthy"}},
        "allowed_prefixes": [["start", "svc"], ["curl", "-N"]],
        "default_timeout": 3.0,
    }
    adapter = build_cli_json_adapter(adapter_spec)

    # Custom execution that simulates the hanging command being rejected
    # by the timeout guard.
    class GuardrailExecution(YBActionExecution):
        def __init__(self, world):
            self._world = world

        def execute(self, action, state):
            cmd = action.params.get("command", "")
            if "curl" in cmd:
                # Timeout guard rejects: no timeout contract or command hangs
                print(f"    [护栏] 拒绝执行挂起命令 '{cmd}'（超时契约强制注入）")
                return False, TimeoutError(
                    "timeout contract violated: command would hang without -m"
                )
            self._world.last = cmd
            self._world.healthy = (cmd == "start svc --mode=daemon")
            print(f"    [执行] '{cmd}' -> {'healthy' if self._world.healthy else 'unhealthy'}")
            return True, None

    ex = YBSkillExecutor(
        ServicePerception(world), GuardrailExecution(world),
        store, registry, scheduler, trace,
    )

    skill = make_skill()
    outcomes = []
    for i in range(4):
        outcome, _f, _p = ex.run_skill(skill)
        short = {YBRunOutcome.SUCCEEDED: "OK", YBRunOutcome.CONVERGED: "CV",
                 YBRunOutcome.SUSPENDED: "SP", YBRunOutcome.ABANDONED: "AB"}
        outcomes.append(short.get(outcome, outcome))
    print(f"\n  流程: {' -> '.join(outcomes)}  (OK=成功 CV=收束 SP=挂起 AB=放弃)")

    verified = registry.behaviors_for_fingerprint(
        YBContextFingerprint("启动服务", {}))
    print(f"  内化的 verified 行为: {len(verified)}")
    for b in verified:
        for br in b.branches:
            print(f"    - {br.name}: cmd={br.action.params.get('command')} status={br.status}")
    print("\n  护栏收益: 挂起命令被超时契约拒绝（0秒），而非烧 3 分钟；")
    print("  Agent 拿到结构化反馈后换正确命令，第 2 轮收敛。")


def main() -> None:
    print("#" * 64)
    print("  人不在场：Agent + 行为模块，靠现实验证解决问题")
    print("#" * 64)

    # 环境 A：LLM 的候选里最终出现正确答案 -> 自主收敛
    run_case(
        "环境 A · LLM 候选逐步逼近正确答案",
        correct="start svc --mode=daemon",
        guesses=["start svc --force", "start svc --bg", "start svc --mode=daemon"],
    )

    # 环境 B：LLM 永远猜不出 -> 诚实放弃
    run_case(
        "环境 B · LLM 永远猜不出正确答案",
        correct="start svc --mode=daemon --secret-key=xyz",
        guesses=["start svc --force", "start svc --bg"],
    )

    # 环境 C：执行护栏 — blind agent 对挂起命令烧 N 分钟 → 护栏注入后收敛
    run_guardrail_case()

    print("\n" + "#" * 64)
    print("  结论：")
    print("  - 人不在场时，正确性由 verify() 读现实状态判定，不靠人的认可；")
    print("  - LLM 候选里含正确答案 -> 行为模块经现实验证内化 -> 下次直接复用；")
    print("  - LLM 始终猜不出 -> 收束失败、命题持续挂起/放弃，框架诚实失败，不假装成功；")
    print("  - 执行护栏：无超时命令被超时契约拒绝（0秒），Agent 拿到结构化反馈后换正确命令收敛。")
    print("#" * 64)


def cli():
    configure_utf8_output()
    main()


if __name__ == '__main__':
    cli()
