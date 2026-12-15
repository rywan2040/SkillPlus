"""
工程加固回归测试：条件严格性、领域无关守卫、命题存储并发、分支守卫诊断、
协作路径分支合并、Shell 可注入性、UTF-8 控制台输出。

Usage: python test_hardening.py
"""

import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from ybkit import (
    YBActionExecution, YBActionKind, YBClarificationSink, YBCollaborativeConvergence,
    YBCondition, YBConditionError, YBSkillAction, YBSkill, YBSkillBehavior,
    YBBehaviorBranch, YBBehaviorRegistry, YBBehaviorStatus, YBSeedBehavior,
    YBContextFingerprint, YBFeedbackItem, YBPerception,
    YBFailureKind, YBFilePropositionStore, YBOpenProposition,
    YBShellActionExecution, YBSkillState, _guard_from_state,
    _keys_in_expression, configure_utf8_output,
)

PASS = "[PASS]"
FAIL = "[FAIL]"
results = []


def check(name: str, cond: bool, detail: str = "") -> None:
    results.append(cond)
    print(f"  {PASS if cond else FAIL} {name}" + (f"  — {detail}" if detail else ""))
    if __name__ != "__main__":
        assert cond, f"{name} {detail}"


def test_condition_strictness():
    print("\n[加固 1] 条件表达式：解析失败显性化 + 缺失键不再静默")
    s = YBSkillState()
    s._values["env"] = "prod"

    cond = YBCondition("env != 'prod'")
    check("已知键 'prod' != 'prod' 为假", cond.evaluate(s) is False)

    missing = YBSkillState()
    check("缺失键的 != 不再猜成真", cond.evaluate(missing) is False)
    check("缺失键可通过 unknown_keys 诊断", "env" in cond.unknown_keys)
    check("缺失键可通过 missing_keys 预检", "env" in cond.missing_keys(missing))
    try:
        cond.evaluate(missing, strict=True)
        raised = False
    except KeyError:
        raised = True
    check("strict=True 对缺失键抛 KeyError", raised)

    try:
        YBCondition("env = ")
        malformed = False
    except YBConditionError:
        malformed = True
    check("畸形条件在构造期抛错而非静默为假", malformed)

    s._values["env"] = 7
    eq = YBCondition("env == 'prod'")
    check("类型不匹配不再被当作字符串比较", eq.evaluate(s) is False)
    check("类型不匹配进入 diagnostics", "env" in eq.diagnostics["type_mismatch"])

    quoted = YBSkillState()
    quoted._values["name"] = "a'b\"c"
    check("守卫字符串含引号仍可安全求值",
          YBCondition('name == "a\'b\\"c"').evaluate(quoted))


def test_domain_agnostic_guard():
    print("\n[加固 2] 环境守卫：不硬编码任何领域键名")
    s = YBSkillState()
    s._values["env_tag"] = " staging "
    s._values["browser_running"] = 1  # 领域键也会被一视同仁地当作环境候选
    s.set_bool("deploy_healthy", True)
    s.set_number("env_profile", 2)

    guard = _guard_from_state(
        s, max_keys=3,
        exclude=_keys_in_expression("deploy_healthy == true"),
    )
    check("目标判据键被排除", "deploy_healthy" not in guard, guard)
    check("标量环境键被保留", "env_tag" in guard and "env_profile" in guard, guard)
    check("领域键不再被硬编码排除", "browser_running" in guard, guard)
    check("布尔观测不伪装成环境", "browser_running == true" not in guard, guard)
    check("字符串守卫安全转义", "staging" in guard, guard)


def test_store_locking():
    print("\n[加固 3] 命题存储：跨实例重载 + 文件锁 + 原子提交")
    tmp = Path(tempfile.gettempdir()) / "yb_hardening_prop.ndjson"
    lock = tmp.with_name(tmp.name + ".lock")
    for f in (tmp, lock):
        if f.exists():
            f.unlink()

    store_a = YBFilePropositionStore(tmp)
    store_b = YBFilePropositionStore(tmp)
    fp = YBContextFingerprint("并发写", {"counter": 1})
    p = store_a.find_or_create_open(fp)
    p.feedback.add(YBFeedbackItem(
        action_params={"command": "try-1"}, verify_expr="ok == true",
        failure_kind=YBFailureKind.VERIFY_UNSATISFIED,
    ))
    store_a.update(p)

    recalled = store_b.propositions_similar_to(fp)
    check("另一个 store 实例读到最新反馈",
          len(recalled) == 1 and len(recalled[0].feedback.items) == 1)
    recalled[0].feedback.add(YBFeedbackItem(
        action_params={"command": "try-2"}, verify_expr="ok == true",
        failure_kind=YBFailureKind.EXECUTION_FAILED,
    ))
    store_b.update(recalled[0])
    check("反向写回不覆盖已有反馈",
          len(store_a.find_or_create_open(fp).feedback.items) == 2)

    def worker(i: int) -> None:
        st = YBFilePropositionStore(tmp)
        st.register_open_proposition(YBOpenProposition(
            identifier=f"thread-{i}",
            fingerprint=YBContextFingerprint(f"parallel-{i}", {}),
        ))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check("并发写入无丢失", len(store_a.snapshot()) >= 7,
          f"rows={len(store_a.snapshot())}")
    check("提交后无临时残片", not list(tmp.parent.glob("." + tmp.name + "*.tmp")))

    for f in (tmp, lock):
        if f.exists():
            f.unlink()


def test_missing_guard_diagnostic():
    print("\n[加固 4] 分支守卫：缺失环境键可诊断，strict 可打断")
    br = YBBehaviorBranch(
        name="prod",
        action=YBSkillAction(
            name="deploy", kind=YBActionKind.SHELL,
            params={"command": "deploy --env prod"},
        ),
        verify_expr="healthy == true",
        env_guard=YBCondition("env != 'staging'"),
    )
    s = YBSkillState()
    check("未知环境时分支保守不匹配", br.matches(s) is False)
    check("缺失守卫键可读", br.missing_guard_keys(s) == {"env"})
    try:
        br.matches(s, strict=True)
        raised = False
    except KeyError:
        raised = True
    check("strict 守卫直接抛错便于定位种子缺陷", raised)


def test_collaborative_branch_merge():
    print("\n[加固 5] 协作路径：同一 intent 继续长分支，不复制行为")

    class Sink(YBClarificationSink):
        def ask(self, question: str, proposition_id: str):
            return {
                "action_params": {"command": "deploy --rolling"},
                "verify_expr": "ok == true",
                "env_guard": "env == 'prod'",
                "source_path": "human:prod",
            }

    class World:
        def __init__(self) -> None:
            self.ok = False

    class Perc(YBPerception):
        def __init__(self, w: World) -> None:
            self._w = w

        def observe(self):
            s = YBSkillState()
            s._values["env"] = "prod"
            s.set_bool("ok", self._w.ok)
            return s, None

    class Exec(YBActionExecution):
        def __init__(self, w: World) -> None:
            self._w = w

        def execute(self, action, state):
            self._w.ok = action.params.get("command") == "deploy --rolling"
            return True, None

    def branch(name: str, guard: str, status: str) -> YBBehaviorBranch:
        return YBBehaviorBranch(
            name=name,
            action=YBSkillAction(name=f"a:{name}", kind=YBActionKind.SHELL,
                                 params={"command": name}),
            verify_expr="ok == true", env_guard=YBCondition(guard), status=status,
        )

    existing = YBSeedBehavior(
        "deploy", "seed:base", {"env", "ok"},
        branches=[
            branch("staging", "env == 'staging'", YBBehaviorStatus.VERIFIED),
            branch("prod-old", "env == 'prod'", YBBehaviorStatus.REJECTED),
        ],
    )
    existing.passed_branch = existing.branches[0]
    registry = YBBehaviorRegistry()
    registry.register(existing)

    skill = YBSkill(
        name="deploy", goal="deploy",
        actions=[YBSkillAction(
            name="base", kind=YBActionKind.SHELL, params={"command": "old"},
            post_condition=YBCondition("ok == true"),
        )],
        fallback_order=["base"],
    )
    p = YBOpenProposition(
        identifier="collab-merge",
        fingerprint=YBContextFingerprint("deploy", {"env": "prod"}),
    )
    world = World()
    converged, _path, child = YBCollaborativeConvergence(
        Sink(), registry=registry,
    ).attempt_converge(p, Exec(world), Perc(world), YBSkillBehavior(skill))

    check("协作种子经现实验证收敛", converged and child is existing)
    check("行为池没有复制出第二个同 intent 行为", len(registry._behaviors) == 1)
    merged = [br for br in existing.branches if br.name == "human:prod"]
    check("人类种子在同一行为上长成新分支", len(merged) == 1,
          f"branches={[br.name for br in existing.branches]}")
    registry.register(child)
    check("新分支被精确晋升为 verified",
          merged[0].status == YBBehaviorStatus.VERIFIED and
          existing.branches[1].status == YBBehaviorStatus.REJECTED)


def test_shell_injection():
    print("\n[加固 6] Shell 执行：平台前缀可注入")
    ex = YBShellActionExecution(shell=[sys.executable, "-c"])
    action = YBSkillAction(
        name="probe", kind=YBActionKind.SHELL,
        params={"command": "raise SystemExit(0)"}, timeout=5,
    )
    ok, err = ex.execute(action, YBSkillState())
    check("注入的 shell 前缀生效", ok and err is None, str(err))


def main() -> None:
    configure_utf8_output()
    print("#" * 64)
    print("  工程加固回归验证")
    print("#" * 64)
    test_condition_strictness()
    test_domain_agnostic_guard()
    test_store_locking()
    test_missing_guard_diagnostic()
    test_collaborative_branch_merge()
    test_shell_injection()
    passed = sum(results)
    total = len(results)
    print("\n" + "#" * 64)
    print(f"  结果: {passed}/{total} 通过")
    print("#" * 64)
    if passed != total:
        sys.exit(1)


if __name__ == "__main__":
    main()
