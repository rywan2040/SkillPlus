"""
针对三个已确认缺陷的回归测试（修复前会失败，修复后应全部通过）：

  缺陷 1：verify() 跨分支 any，未执行环境的分支判据也能让验证通过
  缺陷 2：register() 的 _promote_all 复活已 rejected 的分支
  缺陷 3：置信度衰减把命题踢出召回，Abandoned 死代码，命题库无限增长

Usage: python test_defect_fixes.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from ybkit import (
    YBSkillState, YBCondition, YBActionKind, YBSkillAction,
    YBBehaviorBranch, YBSeedBehavior, YBBehaviorRegistry, YBBehaviorStatus,
    YBContextFingerprint, YBOpenProposition, YBFilePropositionStore,
    YBPropositionStatus, configure_utf8_output,
)

PASS = "[PASS]"
FAIL = "[FAIL]"
results = []


def check(name: str, cond: bool, detail: str = "") -> None:
    results.append(cond)
    print(f"  {PASS if cond else FAIL} {name}" + (f"  — {detail}" if detail else ""))
    if __name__ != "__main__":
        assert cond, f"{name} {detail}"


def mk_branch(name, cmd, verify, guard="true", status=YBBehaviorStatus.PROVISIONAL):
    return YBBehaviorBranch(
        name=name,
        action=YBSkillAction(name=f"a:{name}", kind=YBActionKind.SHELL,
                             params={"command": cmd}, post_condition=YBCondition(verify)),
        verify_expr=verify, env_guard=YBCondition(guard), status=status,
    )


def test_defect1():
    print("\n[缺陷 1] 分支级验证：只认实际执行分支的判据")
    # home 分支判据为真；work 分支判据为假。现场是 work 环境。
    home = mk_branch("home", "use-home", "logged_in == true", "env == 'home'")
    work = mk_branch("work", "use-work", "svc_ok == true", "env == 'work'")
    b = YBSeedBehavior("test", "s", {"logged_in", "svc_ok", "env"}, branches=[home, work])

    s = YBSkillState()
    s._values["env"] = "work"
    s.set_bool("logged_in", True)   # home 判据碰巧成立
    s.set_bool("svc_ok", False)     # 实际执行的 work 判据不成立

    check("verify(无指定分支) 不因 home 成立而误判",
          b.verify(s, None, None) is False,
          "env_guard 过滤后 work 分支判据为假")

    # 关键：执行的是 work 分支，必须用 work 的判据判定 → False
    check("verify_branch(work) 拒绝未通过自己判据的分支",
          b.verify_branch(s, work) is False,
          "work 分支判据 svc_ok==false → 拒绝")

    # 反过来：home 分支在 home 环境判据成立 → 通过
    s2 = YBSkillState()
    s2._values["env"] = "home"
    s2.set_bool("logged_in", True)
    check("verify_branch(home) 通过自判据成立的分支",
          b.verify_branch(s2, home) is True)


def test_defect2():
    print("\n[缺陷 2] register 不复活 rejected 分支")
    staging = mk_branch("staging", "deploy staging", "ok == true",
                        "env == 'staging'", YBBehaviorStatus.VERIFIED)
    prod = mk_branch("prod", "deploy prod", "ok == true",
                     "env == 'prod'", YBBehaviorStatus.REJECTED)
    b = YBSeedBehavior("deploy", "s", set(), branches=[staging, prod])
    b.passed_branch = staging  # 本次只有 staging 通过现实检验

    reg = YBBehaviorRegistry()
    reg.register(b)

    statuses = [(br.name, br.status) for br in b.branches]
    check("已通过的 staging 保持 verified",
          staging.status == YBBehaviorStatus.VERIFIED, str(statuses))
    check("已 rejected 的 prod 未被复活",
          prod.status == YBBehaviorStatus.REJECTED, str(statuses))

    # 反向场景：再次用 prod 作为通过分支注册，staging（verified）不该被动，
    # prod 应该被精确晋升。
    b.passed_branch = prod
    reg.register(b)
    check("prod 作为通过分支被精确晋升",
          prod.status == YBBehaviorStatus.VERIFIED)
    check("staging 已 verified 保持",
          staging.status == YBBehaviorStatus.VERIFIED)


def test_defect3():
    print("\n[缺陷 3] 召回不受置信度截断 + 命题合并 + Abandoned 可达")
    import tempfile
    tmp = Path(tempfile.gettempdir()) / "yb_defect3_prop.ndjson"
    if tmp.exists():
        tmp.unlink()
    store = YBFilePropositionStore(tmp, recall_threshold=0.50)

    fp = YBContextFingerprint("启动服务", {"svc_healthy": False, "env_tag": "A"},
                              ["old_template"])
    p = YBOpenProposition(identifier="p1", fingerprint=fp)
    store.register_open_proposition(p)

    # 模拟 5 轮失败：每次 decrement confidence，然后 suspend 应合并而非新建
    ids = {p.identifier}
    for i in range(5):
        p.convergence_attempts += 1
        p.confidence *= 0.85
        store.update(p)
        merged = store.find_or_create_open(fp)
        ids.add(merged.identifier)
        p = merged

    check("失败重试不断累积 attempts 到 max",
          p.convergence_attempts == 5, f"attempts={p.convergence_attempts}")
    check("命题库只有一条命题（不无限增长）",
          len(ids) == 1 and len(store._items) == 1,
          f"distinct ids={len(ids)}, store={len(store._items)}")

    # 关键：即使 confidence 已跌到 0.44，仍能召回该命题
    check("低置信度命题仍可被召回（衰减只排序不切断）",
          len(store.propositions_similar_to(fp)) == 1,
          f"confidence={p.confidence:.3f}")

    # mark_abandoned 真正可达
    store.mark_abandoned(p.identifier, "当前观测能力下不可解")
    p2 = store._items[p.identifier]
    check("Abandoned 状态可被设置并写入",
          p2.status == YBPropositionStatus.ABANDONED)
    check("已 Abandoned 命题不再召回",
          len(store.propositions_similar_to(fp)) == 0)

    if tmp.exists():
        tmp.unlink()


def main():
    configure_utf8_output()
    print("#" * 64)
    print("  三个已确认缺陷的修复验证")
    print("#" * 64)
    test_defect1()
    test_defect2()
    test_defect3()
    passed = sum(results)
    total = len(results)
    print("\n" + "#" * 64)
    print(f"  结果: {passed}/{total} 通过")
    print("#" * 64)
    if passed != total:
        sys.exit(1)


if __name__ == "__main__":
    main()
