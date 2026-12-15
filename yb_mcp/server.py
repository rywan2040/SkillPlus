"""把 SkillPlus 行为模块暴露成 MCP 工具。

Agent 本身就是 LLM：框架跑到"该提出候选种子"或"该问人"那一点就停下，把请求
交回 Agent；Agent 用 yb_propose_seed 回答后继续跑完。正确性仍然只由 verify()
读现实判定——这里没有"标记成功"的工具。

安全边界就是 adapter：skill_json 和种子里的动作参数都由 Agent 提供，adapter
决定它们到底会不会真的执行。换成 shell adapter 之前，先想清楚谁在写种子。

用法:
    python yb_mcp/server.py --adapter adapter.py --workspace workspace

adapter.py 需提供 build(workspace: Path) -> dict，至少返回
{"perception": YBPerception, "execution": YBActionExecution}；
命题库、行为注册表、trace、run 句柄由本服务按 workspace 统一落盘。
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import os
import sys
import threading
import uuid
from pathlib import Path
from typing import Any, Iterator

sys.path.insert(0, str(Path(__file__).parent.parent))

import anyio
from mcp.server.fastmcp import FastMCP

from ybkit.subskills import build_sub_skill_provider as _build_sub_skill_provider
from ybkit import (
    YBAutonomousConvergence, YBBehaviorRegistry, YBBehaviorSynthesizer,
    YBCondition, YBClarificationSink, YBCollaborativeConvergence,
    YBConvergenceScheduler, YBFilePropositionStore, YBSkillExecutor,
    YBSkillLoader, YBTraceLog, YBBehaviorStatus, configure_utf8_output,
    _file_lock, _positive_number,
)

MAX_ATTEMPTS = 5
MAX_RUNS = 50
TRACE_TAIL = 10

mcp = FastMCP("ybkit")
_CTX: dict[str, Any] = {}
_RUNS: dict[str, dict[str, Any]] = {}
# 工具体跑在线程里（避免阻塞事件循环），注册表和命题库都不是线程安全的，
# 所以所有工具体串行化。
_LOCK = threading.RLock()
_RUNS_THREAD_LOCK = threading.RLock()


class NeedSeed(Exception):
    """框架需要 Agent（或它转述的人）给出一个行为种子。"""

    def __init__(self, request: dict[str, Any]) -> None:
        super().__init__(request.get("channel", ""))
        self.request = request


@contextlib.contextmanager
def _stdout_to_stderr() -> Iterator[None]:
    """框架和 adapter 会往 stdout 打日志，那会污染 stdio 上的 JSON-RPC。

    传输层在会话启动时已经捕获了 stdout，这里换掉 sys.stdout 不影响协议输出。
    """
    real = sys.stdout
    sys.stdout = sys.stderr
    try:
        yield
    finally:
        sys.stdout = real


def _write_json_atomic(path: Path, data: Any) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def _load_runs(path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Only a missing table is empty. Never silently discard unreadable runs."""
    if path is None:
        path = _CTX["runs_path"]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"Invalid run table: {path}")
    runs: dict[str, dict[str, Any]] = {}
    for rid, row in data.items():
        if not isinstance(row, dict) or not isinstance(row.get("skill_json"), str):
            raise ValueError(f"Invalid run {rid!r} in {path}")
        seeds = row.get("seeds", [])
        if not isinstance(seeds, list) or not all(isinstance(s, dict) for s in seeds):
            raise ValueError(f"Invalid seeds for run {rid!r} in {path}")
        runs[rid] = {"id": rid, "skill_json": row["skill_json"], "seeds": seeds}
    return runs


def _save_runs() -> None:
    """Write the whole run table.

    进程间用文件锁串行化（与命题库/注册表同一把锁机制），但**不重载再写**：
    两个 MCP 服务进程共用一个 workspace 时，仍是后写者覆盖先写者——和
    YBBehaviorRegistry 的约束一致，一个 workspace 只应由一个服务进程拥有。
    """
    while len(_RUNS) > MAX_RUNS:
        _RUNS.pop(next(iter(_RUNS)))
    with _file_lock(_CTX["runs_path"], _RUNS_THREAD_LOCK):
        _write_json_atomic(_CTX["runs_path"], _RUNS)


def _touch_run(run: dict[str, Any]) -> None:
    """最近用过的 run 排到最后，淘汰时先掉最久没用的。"""
    _RUNS.pop(run["id"], None)
    _RUNS[run["id"]] = run


def _proposition_view(p) -> dict[str, Any]:
    return {
        "id": p.identifier,
        "goal": p.fingerprint.goal,
        "status": p.status,
        "attempts": p.convergence_attempts,
        "stagnation": p.stagnation_count,
        "confidence": round(p.confidence, 3),
        "state": p.fingerprint.state_snapshot,
        "attempted_actions": p.fingerprint.attempted_actions,
        "feedback": p.feedback.summary(),
        "rejected_commands": p.feedback.rejected_commands(),
    }


SEED_CONTRACT = {
    "kind": "entry_alias | spatial | precondition | wait | intent",
    "action_params": '要执行的动作参数，例如 {"command": "..."}',
    "verify_expr": "怎么算成功（必填——只有命令不构成行为）",
    "env_guard": "可选：什么环境下这条分支适用",
    "source_path": "来源标记，例如 llm:xxx 或 human:xxx",
    "status": "只能是 provisional（默认）；verified/rejected 由现实验证决定，不接受自称",
}


def _seed_request(p, state, behavior, channel: str, question: str | None = None) -> dict[str, Any]:
    req: dict[str, Any] = {
        "channel": channel,
        "proposition": _proposition_view(p),
        "observed_state": state.snapshot(),
        "goal_verify_expr": behavior.verify_expression(),
        "seed_contract": SEED_CONTRACT,
    }
    if question:
        req["question"] = question
    return req


def _seed_problems(seeds: list[Any]) -> list[str]:
    """按框架 spawn()/grow_branch() 真正接受的形状校验，并提前编译条件表达式。"""
    problems: list[str] = []
    for i, s in enumerate(seeds):
        if not isinstance(s, dict):
            problems.append(f"seeds[{i}] 不是对象")
            continue
        params = s.get("action_params")
        if params is not None and not isinstance(params, dict):
            problems.append(f"seeds[{i}] action_params 必须是对象，实际是 {type(params).__name__}")
        elif not (params or s.get("command") or s.get("answer")):
            problems.append(f"seeds[{i}] 缺 action_params")
        for field in ("command", "answer"):
            value = s.get(field)
            if value is not None and not isinstance(value, str):
                problems.append(f"seeds[{i}] {field} 必须是字符串，实际是 {type(value).__name__}")
        if not s.get("verify_expr"):
            problems.append(f"seeds[{i}] 缺 verify_expr（只有命令不构成行为）")
        for field in ("verify_expr", "env_guard", "pre"):
            expr = s.get(field)
            if expr is None or expr == "":
                # 空串等同缺省：框架会按"未给"处理（env_guard 缺省时从状态推导）
                continue
            if not isinstance(expr, str):
                problems.append(f"seeds[{i}] {field} 必须是字符串，实际是 {type(expr).__name__}")
                continue
            try:
                YBCondition(expr)
            except ValueError as e:
                problems.append(f"seeds[{i}] {field} 语法错误: {e}")
        for field in ("timeout", "poll_interval"):
            if field not in s:
                continue
            try:
                _positive_number(s[field], field)
            except ValueError as e:
                problems.append(f"seeds[{i}] {e}")
        kind = s.get("action_kind")
        if kind is not None and not isinstance(kind, str):
            problems.append(f"seeds[{i}] action_kind 必须是字符串，实际是 {type(kind).__name__}")
        for field in ("kind", "name", "source_path", "action_name"):
            value = s.get(field)
            if value is not None and not isinstance(value, str):
                problems.append(f"seeds[{i}] {field} 必须是字符串，实际是 {type(value).__name__}")
        status = s.get("status")
        if status is not None and status != YBBehaviorStatus.PROVISIONAL:
            problems.append(
                f"seeds[{i}] status 只能是 provisional（verified/rejected 只能由现实验证改变），"
                f"实际是 {status!r}"
            )
    return problems


class AgentSynthesizer(YBBehaviorSynthesizer):
    """没有种子可给时抛出 NeedSeed，把控制权交回 Agent。"""

    def __init__(self, queue: list[dict[str, Any]]) -> None:
        self._queue = queue

    def synthesize(self, p, state, behavior, feedback=None):
        if self._queue:
            seeds, self._queue[:] = list(self._queue), []
            return seeds
        raise NeedSeed(_seed_request(p, state, behavior, "autonomous"))


class AgentSink(YBClarificationSink):
    """协作通道：Agent 转述人的答案后，用同一个 yb_propose_seed 提交。"""

    def __init__(self, queue: list[dict[str, Any]]) -> None:
        self._queue = queue

    def ask(self, question: str, proposition_id: str):
        if self._queue:
            return self._queue.pop(0)
        p = next((x for x in _CTX["store"].snapshot() if x.identifier == proposition_id), None)
        req = {"channel": "collaborative", "question": question,
               "proposition_id": proposition_id, "seed_contract": SEED_CONTRACT}
        if p is not None:
            req["proposition"] = _proposition_view(p)
        raise NeedSeed(req)


def _init(adapter_path: str, workspace: str) -> None:
    from ybkit.workspace import Workspace
    ws = Path(workspace)
    ws.mkdir(parents=True, exist_ok=True)
    spec = importlib.util.spec_from_file_location("yb_adapter", adapter_path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"无法加载 adapter: {adapter_path}")
    module = importlib.util.module_from_spec(spec)
    with _stdout_to_stderr():
        spec.loader.exec_module(module)
        built = module.build(ws) if hasattr(module, "build") else None
    if not isinstance(built, dict):
        raise SystemExit(f"adapter 必须提供 build(workspace) -> dict: {adapter_path}")
    missing = [k for k in ("perception", "execution") if k not in built]
    if missing:
        raise SystemExit(f"adapter 缺少必需的键: {missing}")

    paths = Workspace.open(ws)
    with _LOCK:
        # Stage the whole context before switching workspaces.
        runs = _load_runs(paths.runs)
        _CTX.update(workspace=ws, perception=built["perception"], execution=built["execution"],
                    store=YBFilePropositionStore(paths.propositions),
                    registry=YBBehaviorRegistry(paths.behaviors),
                    trace=YBTraceLog(paths.trace), trace_path=paths.trace, runs_path=paths.runs)
        _RUNS.clear()
        _RUNS.update(runs)


def _run_once(run: dict[str, Any]) -> dict[str, Any]:
    skill, err = YBSkillLoader().load_from_json(run["skill_json"])
    if skill is None:
        return {"status": "error", "run_id": run["id"], "error": err}

    queue: list[dict[str, Any]] = list(run["seeds"])
    run["seeds"] = []
    syn = AgentSynthesizer(queue)
    sink = AgentSink(queue)
    scheduler = YBConvergenceScheduler(
        YBAutonomousConvergence(synthesizer=syn, registry=_CTX["registry"]),
        YBCollaborativeConvergence(sink),
        _CTX["store"], max_attempts=MAX_ATTEMPTS,
        synthesizer=syn, registry=_CTX["registry"],
    )
    executor = YBSkillExecutor(
        _CTX["perception"], _CTX["execution"], _CTX["store"],
        _CTX["registry"], scheduler, _CTX["trace"],
    )
    try:
        sub_skill_provider = _build_sub_skill_provider(_CTX["workspace"] / "sub_skills")
        # Resolve every declared child (and descendants) before execution so a
        # missing/invalid child cannot be silently skipped by the executor.
        for sub_skill_name in skill.sub_skills:
            sub_skill_provider(sub_skill_name)
        executor.set_sub_skill_provider(sub_skill_provider)
        with _stdout_to_stderr():
            outcome, failure, pid = executor.run_skill(skill)
    except NeedSeed as e:
        # 没用掉的种子留给下一轮——不管这一轮是停下来问人，还是跑完了。
        run["seeds"] = queue
        _save_runs()
        return {"status": "need_seed", "run_id": run["id"],
                "unused_seeds": len(queue), **e.request}
    except Exception as e:
        # 适配器或框架抛出的意外异常不能吞掉队列：种子还回去，Agent 改完还能再试。
        run["seeds"] = queue
        _save_runs()
        return {"status": "error", "run_id": run["id"],
                "error": f"{type(e).__name__}: {e}", "unused_seeds": len(queue)}
    run["seeds"] = queue
    _save_runs()
    return {
        "status": "done", "run_id": run["id"], "outcome": outcome,
        "failure": failure.type if failure else None, "proposition_id": pid,
        "unused_seeds": len(queue),
    }


def _do_validate(skill_json: str) -> dict[str, Any]:
    with _LOCK:
        skill, err = YBSkillLoader().load_from_json(skill_json)
        if skill is None:
            return {"valid": False, "error": err}
        return {
            "valid": True, "name": skill.name, "goal": skill.goal,
            "actions": [a.name for a in skill.actions],
            "fallback_order": list(skill.fallback_order),
        }


def _same_skill(a: str, b: str) -> bool:
    try:
        return json.loads(a) == json.loads(b)
    except (json.JSONDecodeError, TypeError):
        return a == b


def _do_run(skill_json: str, run_id: str) -> dict[str, Any]:
    with _LOCK:
        rid = run_id or str(uuid.uuid4())
        run = _RUNS.get(rid)
        if run is None:
            run = {"id": rid, "skill_json": skill_json, "seeds": []}
        elif not _same_skill(run["skill_json"], skill_json):
            # 换 skill 只能换 run_id：否则这个 run 里排队的种子会被套到新 skill 上。
            return {"status": "error", "run_id": rid,
                    "error": "该 run_id 已绑定另一个 skill；换 skill 请用新的 run_id"}
        _touch_run(run)
        _save_runs()
        return _run_once(run)


def _do_propose(run_id: str, seeds: list[Any]) -> dict[str, Any]:
    with _LOCK:
        run = _RUNS.get(run_id)
        if run is None:
            return {"status": "error",
                    "error": f"未知的 run_id: {run_id}（服务重启后请重新 yb_run）"}
        problems = _seed_problems(seeds)
        if problems:
            return {"status": "error", "run_id": run_id, "error": "；".join(problems)}
        run["seeds"].extend(seeds)
        _touch_run(run)
        _save_runs()
        return _run_once(run)


def _do_inspect(goal: str) -> dict[str, Any]:
    with _LOCK:
        propositions = [
            _proposition_view(p) for p in _CTX["store"].snapshot()
            if not goal or goal in p.fingerprint.goal
        ]
        behaviors = []
        for b in _CTX["registry"].behaviors():
            if goal and goal not in b.intent:
                continue
            behaviors.append({
                "intent": b.intent,
                "source_path": b.source_path,
                "status": getattr(b, "status", None),
                "branches": [{
                    "name": br.name,
                    "status": br.status,
                    "env_guard": br.env_guard.expression,
                    "verify_expr": br.verify_expr,
                    "action_params": br.action.params,
                } for br in getattr(b, "branches", [])],
            })
        trace: list[dict[str, Any]] = []
        path = _CTX["trace_path"]
        if path.exists():
            # NDJSON uses LF as its record separator. splitlines() would also
            # split legal U+2028/U+2029 characters inside serialized strings.
            lines = [
                line for line in path.read_text(encoding="utf-8").split("\n")
                if line.strip()
            ]
            for line in lines[-TRACE_TAIL:]:
                try:
                    trace.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return {"propositions": propositions, "behaviors": behaviors, "recent_trace": trace}


@mcp.tool()
async def yb_validate_skill(skill_json: str) -> dict[str, Any]:
    """校验一份 skill JSON 能否通过 YBSkillLoader。写完 skill 先过这一关。"""
    return await anyio.to_thread.run_sync(_do_validate, skill_json)


@mcp.tool()
async def yb_run(skill_json: str, run_id: str = "") -> dict[str, Any]:
    """执行一份 skill。

    框架会一路跑到需要你出手为止：返回 status=need_seed 时，按 seed_contract
    用 yb_propose_seed 提交候选种子；返回 status=done 时 outcome 由框架给出，
    成功与否只取决于 verify() 对现实的判定。unused_seeds 是这一轮没用上的种子，
    它们会留到下一轮。带 run_id 续跑时必须传同一份 skill，换 skill 请换 run_id。
    """
    return await anyio.to_thread.run_sync(_do_run, skill_json, run_id)


@mcp.tool()
async def yb_propose_seed(run_id: str, seeds: list[dict[str, Any]]) -> dict[str, Any]:
    """提交候选行为种子并继续这一轮。

    每个种子必须同时带动作参数（action_params，或 command / answer）和
    verify_expr——只给命令字符串是数据，不是行为。条件表达式语法错误、字段类型
    不对都会在这里被拒，不会炸掉整轮。人给的答案也走这里，source_path 标成
    human:xxx。
    """
    return await anyio.to_thread.run_sync(_do_propose, run_id, seeds)


@mcp.tool()
async def yb_inspect(goal: str = "") -> dict[str, Any]:
    """查看命题、已内化的行为分支和最近的执行轨迹。goal 留空则返回全部。"""
    return await anyio.to_thread.run_sync(_do_inspect, goal)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--adapter", required=True, help="提供 build(workspace) 的 python 文件")
    ap.add_argument("--workspace", default="workspace")
    args = ap.parse_args()
    configure_utf8_output()
    _init(args.adapter, args.workspace)
    mcp.run()


if __name__ == "__main__":
    main()
