"""
MCP 工具面回归测试：种子校验、畸形种子不污染注册表、异常兜底与队列保留、
run/skill 绑定、感知/执行实现的诚实失败。

需要 `pip install mcp`（mcp_server 依赖 FastMCP）。

Usage: python test_mcp_surface.py
"""

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from yb_mcp import server as M
from ybkit import (
    YBBehaviorStatus, YBMouseActionExecution, YBProcessPerception,
    YBScreenshotPerception, YBSkillAction, YBSkillBehavior, YBSkillLoader,
    YBSkillState, configure_utf8_output,
)

PASS = "[PASS]"
FAIL = "[FAIL]"
results = []

REPO = Path(__file__).resolve().parents[2]
DEMO_ADAPTER = REPO / "yb_mcp" / "adapter_demo.py"

CRASH_ADAPTER = '''
import sys
from pathlib import Path
sys.path.insert(0, r"{repo}")
from ybkit import YBPerception, YBActionExecution


class BoomPerception(YBPerception):
    def observe(self):
        raise RuntimeError("perception boom")


class NoopExecution(YBActionExecution):
    def execute(self, action, state):
        return True, None


def build(workspace: Path) -> dict:
    return {{"perception": BoomPerception(), "execution": NoopExecution()}}
'''

SKILL = json.dumps({
    "name": "demo",
    "goal": "打开办公套件",
    "actions": [{
        "name": "open app", "kind": "shell",
        "params": {"command": "open app"}, "post": "app_running == true",
    }],
    "fallback_order": ["open app"],
}, ensure_ascii=False)

GOOD_SEED = {
    "action_params": {"command": "launch app --profile=office"},
    "verify_expr": "app_running == true",
    "source_path": "human:office",
}


def check(name: str, cond: bool, detail: str = "") -> None:
    results.append(bool(cond))
    print(f"  {PASS if cond else FAIL} {name}" + (f"  — {detail}" if detail else ""))
    if __name__ != '__main__':
        assert cond, f'{name}: {detail}'


def init(adapter: Path, workspace: Path) -> None:
    M._RUNS.clear()
    M._init(str(adapter), str(workspace))


def test_seed_validation():
    print("\n[MCP 1] 种子校验：类型与状态在工具边界就被拒")
    bad = {
        "action_params 不是对象": {"action_params": "open app", "verify_expr": "a == 1"},
        "缺 verify_expr": {"action_params": {"command": "x"}},
        "verify_expr 语法错": {"action_params": {"command": "x"}, "verify_expr": "a =="},
        "verify_expr 非字符串": {"action_params": {"command": "x"}, "verify_expr": 123},
        "timeout 非数字": {"action_params": {"command": "x"}, "verify_expr": "a == 1", "timeout": None},
        "name 非字符串": {"action_params": {"command": "x"}, "verify_expr": "a == 1", "name": 7},
        "source_path 非字符串": {"action_params": {"command": "x"}, "verify_expr": "a == 1", "source_path": []},
        "kind 非字符串": {"action_params": {"command": "x"}, "verify_expr": "a == 1", "kind": 3},
        "action_name 非字符串": {"action_params": {"command": "x"}, "verify_expr": "a == 1", "action_name": {}},
        "status 非法": {"action_params": {"command": "x"}, "verify_expr": "a == 1", "status": "bogus"},
        "status 自称 verified": {"action_params": {"command": "x"}, "verify_expr": "a == 1",
                                "status": YBBehaviorStatus.VERIFIED},
        "timeout 为 0": {"action_params": {"command": "x"}, "verify_expr": "a == 1", "timeout": 0},
        "timeout 为负": {"action_params": {"command": "x"}, "verify_expr": "a == 1", "timeout": -1},
        "timeout 为 inf": {"action_params": {"command": "x"}, "verify_expr": "a == 1",
                          "timeout": float("inf")},
        "poll_interval 为 nan": {"action_params": {"command": "x"}, "verify_expr": "a == 1",
                                "poll_interval": float("nan")},
        "command 非字符串": {"command": 7, "verify_expr": "a == 1"},
        "answer 非字符串": {"answer": ["a"], "verify_expr": "a == 1"},
    }
    for label, seed in bad.items():
        problems = M._seed_problems([seed])
        check(f"{label} 被拒", bool(problems), problems[0] if problems else "竟然通过了")

    check("合法种子通过", M._seed_problems([GOOD_SEED]) == [])
    check("command 旧形状通过",
          M._seed_problems([{"command": "x", "verify_expr": "a == 1"}]) == [])
    check("非对象种子被拒", bool(M._seed_problems(["open app"])))
    check("status 显式 null 视为未声明", M._seed_problems([{**GOOD_SEED, "status": None}]) == [])


def test_library_rejects_malformed():
    print("\n[MCP 2] 库层 spawn/grow_branch 拒绝畸形种子（注册表不被污染）")
    skill, err = YBSkillLoader().load_from_json(SKILL)
    check("skill 加载成功", skill is not None, err or "")
    behavior = YBSkillBehavior(skill)

    for label, seed in {
        "action_params 是字符串": {"action_params": "open app", "verify_expr": "app_running == true"},
        "timeout 是 null": {"action_params": {"command": "x"}, "verify_expr": "app_running == true", "timeout": None},
        "status 自称 verified": {"action_params": {"command": "x"}, "verify_expr": "app_running == true",
                                "status": YBBehaviorStatus.VERIFIED},
        "timeout 是 0": {"action_params": {"command": "x"}, "verify_expr": "app_running == true",
                        "timeout": 0},
        "poll_interval 是负数": {"action_params": {"command": "x"}, "verify_expr": "app_running == true",
                               "poll_interval": -0.5},
        "timeout 是 inf": {"action_params": {"command": "x"}, "verify_expr": "app_running == true",
                          "timeout": float("inf")},
        "command 不是字符串": {"command": 7, "verify_expr": "app_running == true"},
        "answer 不是字符串": {"answer": {"text": "a"}, "verify_expr": "app_running == true"},
    }.items():
        try:
            behavior.spawn(seed, goal="打开办公套件")
            raised = False
        except ValueError:
            raised = True
        check(f"spawn 拒绝：{label}", raised)

    null_status = behavior.spawn({**GOOD_SEED, "status": None}, goal="打开办公套件")
    check("spawn 接受 status 显式 null",
          null_status.branches[0].status == YBBehaviorStatus.PROVISIONAL,
          str(null_status.branches[0].status))

    child = behavior.spawn(GOOD_SEED, goal="打开办公套件")
    before = len(child.branches)
    try:
        child.grow_branch({"action_params": {"command": "y"}, "verify_expr": "app_running == true",
                           "status": "bogus"})
        rejected = False
    except ValueError:
        rejected = True
    check("grow_branch 拒绝非法 status", rejected)
    check("被拒的种子没有留下分支", len(child.branches) == before, f"{before} -> {len(child.branches)}")


def test_action_numbers():
    print("\n[MCP 2b] skill JSON 里的 timeout / poll_interval 也要是有限正数")
    for label, extra in {"timeout 为 0": {"timeout": 0}, "poll_interval 为负": {"poll_interval": -1},
                         "timeout 为 inf": {"timeout": float("inf")}}.items():
        raw = json.loads(SKILL)
        raw["actions"][0].update(extra)
        skill, err = YBSkillLoader().load_from_json(json.dumps(raw, ensure_ascii=False))
        check(f"loader 拒绝：{label}", skill is None and bool(err), str(err)[:80])


def test_seed_rejected_feedback(tmp_path: Path):
    print("\n[MCP 3] 被拒种子进反馈（seed_rejected），注册表保持干净")
    ws = tmp_path / "feedback"
    init(DEMO_ADAPTER, ws)
    first = M._do_run(SKILL, "rid-feedback")
    check("首轮挂起", first.get("outcome") == "Suspended", str(first.get("outcome")))

    # 绕过服务端预校验，直接把畸形种子塞进队列，验证框架侧的处理
    run = M._RUNS["rid-feedback"]
    run["seeds"] = [{"action_params": {"command": "x"}, "verify_expr": "app_running == true",
                     "poll_interval": "abc", "source_path": "llm:bad"}]
    out = M._run_once(run)
    check("坏种子不会炸掉整轮", out.get("status") == "done", str(out.get("status")))

    view = M._do_inspect("打开办公套件")["propositions"][0]
    check("反馈里记下了被拒种子", "seed_rejected" in json.dumps(view, ensure_ascii=False)
          or "拒绝" in view["feedback"], view["feedback"][:80])
    check("rejected_commands 能看到这条命令", "x" in (view["rejected_commands"] or []),
          str(view["rejected_commands"]))
    check("注册表没有被畸形行为污染", M._CTX["registry"].behaviors() == [],
          str([b.source_path for b in M._CTX["registry"].behaviors()]))

    out = M._do_propose("rid-feedback", [GOOD_SEED])
    check("正确种子仍然收敛", out.get("outcome") == "Converged", str(out.get("outcome")))


def test_crash_keeps_queue(tmp_path: Path):
    print("\n[MCP 4] 适配器异常：结构化错误 + 队列不丢")
    adapter = tmp_path / "crash_adapter.py"
    adapter.write_text(CRASH_ADAPTER.format(repo=REPO), encoding="utf-8")
    ws = tmp_path / "crash"
    init(adapter, ws)

    rid = "rid-crash"
    M._RUNS[rid] = {"id": rid, "skill_json": SKILL, "seeds": []}
    out = M._do_propose(rid, [GOOD_SEED])
    check("返回结构化错误而不是抛异常", out.get("status") == "error", str(out.get("status")))
    check("错误信息带原始异常", "perception boom" in out.get("error", ""), out.get("error", ""))
    check("内存里的种子还在", len(M._RUNS[rid]["seeds"]) == 1)
    disk = json.loads(M._CTX["runs_path"].read_text(encoding="utf-8"))
    check("磁盘上的种子还在", len(disk[rid]["seeds"]) == 1)


def test_run_binding(tmp_path: Path):
    print("\n[MCP 5] run 与 skill 绑定：换 skill 必须换 run_id")
    init(DEMO_ADAPTER, tmp_path / "binding")
    M._do_run(SKILL, "rid-bound")
    other = json.dumps({"name": "other", "goal": "别的目标", "actions": [], "fallback_order": []})
    out = M._do_run(other, "rid-bound")
    check("换 skill 被拒", out.get("status") == "error" and "run_id" in out.get("error", ""),
          out.get("error", ""))


def test_honest_perceptions():
    print("\n[MCP 6] 感知/执行实现不再假装成功")
    try:
        YBScreenshotPerception(lambda png: YBSkillState())
        raised = False
    except TypeError:
        raised = True
    check("截图感知缺 capture 在构造期就报错", raised)

    shot = YBScreenshotPerception(lambda png: YBSkillState(), capture=lambda: b"frame")
    state, err = shot.observe()
    check("给了 capture 就正常工作", err is None and isinstance(state, YBSkillState))

    mouse = YBMouseActionExecution()
    ok, err = mouse.execute(YBSkillAction(name="click", params={"x": 1, "y": 2}), YBSkillState())
    check("鼠标执行器无后端时返回失败而不是假装点击", ok is False and err is not None, str(err))

    hits = []
    mouse = YBMouseActionExecution(lambda x, y, d: hits.append((x, y, d)))
    ok, err = mouse.execute(
        YBSkillAction(name="click", params={"x": 1, "y": 2, "click": "double"}), YBSkillState())
    check("注入后端后真正执行", ok is True and hits == [(1.0, 2.0, True)], str(hits))

    from unittest.mock import patch
    probe = YBProcessPerception(['python'])
    command = 'tasklist' if os.name == 'nt' else 'ps'
    state, err = probe.observe()
    if shutil.which(command):
        check('系统进程查询成功', err is None, str(err))
    else:
        check('缺少系统命令时返回具体错误', isinstance(err, FileNotFoundError)
              and err.filename == command, str(err))
    with patch.object(probe, '_list_processes', return_value='Python'):
        state, err = probe.observe()
        check('识别匹配进程', err is None and state.snapshot()['browser_running'] is True)


def main() -> None:
    configure_utf8_output()
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        test_seed_validation()
        test_library_rejects_malformed()
        test_action_numbers()
        test_seed_rejected_feedback(tmp)
        test_crash_keeps_queue(tmp)
        test_run_binding(tmp)
        test_honest_perceptions()

    passed = sum(1 for r in results if r)
    print("\n" + "#" * 64)
    print(f"  结果: {passed}/{len(results)} 通过")
    print("#" * 64)
    sys.exit(0 if passed == len(results) else 1)


if __name__ == "__main__":
    main()
