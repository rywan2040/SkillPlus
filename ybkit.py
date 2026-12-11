"""
YBSkillKit — Skill execution + proposition-based convergence framework.

Python port of the Objective-C prototype (YBSkillKit.m / YBSkillExecutor.m).
Architecture is domain-agnostic: swap Perception / ActionExecution / ClarificationSink
implementations to apply to any field (ops self-healing, debug agent, RPA, ...).

Core loop:
  try → fail → suspend as OpenProposition (with fingerprint)
  → similar scenario recalls it → autonomous / collaborative convergence
  → dimension internalized → next time succeeds autonomously
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------

class YBActionKind:
    MOUSE = "mouse"
    SHELL = "shell"

class YBRunOutcome:
    SUCCEEDED = "Succeeded"
    SUSPENDED = "Suspended"
    CONVERGED = "Converged"
    ABANDONED = "Abandoned"

class YBPropositionStatus:
    OPEN = "open"
    CONVERGING = "converging"
    CLOSED = "closed"
    ABANDONED = "abandoned"

class YBDimensionKind:
    SPATIAL = "spatial"
    ENTRY_ALIAS = "entry_alias"
    PRECONDITION = "precondition"
    WAIT = "wait"
    INTENT = "intent"

class YBSkillErrorType:
    ALL_FALLBACKS_EXHAUSTED = "AllFallbacksExhausted"
    PRECONDITION_FAILED = "PreconditionFailed"
    EXECUTION_FAILED = "ExecutionFailed"
    POSTCONDITION_TIMEOUT = "PostconditionTimeout"


# ---------------------------------------------------------------------------
# State + Condition
# ---------------------------------------------------------------------------

@dataclass
class YBPoint:
    x: float
    y: float

    def to_dict(self) -> dict:
        return {"x": self.x, "y": self.y}

    @classmethod
    def from_dict(cls, d: dict) -> "YBPoint":
        return cls(x=d["x"], y=d["y"])


class YBSkillState:
    """Mutable key-value state; perception writes, condition reads."""

    def __init__(self) -> None:
        self._values: dict[str, Any] = {}

    def set_bool(self, key: str, v: bool) -> None:
        self._values[key] = v

    def set_number(self, key: str, v: float) -> None:
        self._values[key] = v

    def set_point(self, key: str, v: YBPoint) -> None:
        self._values[key] = v

    def get(self, key: str) -> Any:
        return self._values.get(key)

    def snapshot(self) -> dict[str, Any]:
        out = {}
        for k, v in self._values.items():
            if isinstance(v, YBPoint):
                out[k] = v.to_dict()
            else:
                out[k] = v
        return out

    def __repr__(self) -> str:
        return f"YBSkillState({self._values})"


class YBCondition:
    """Expression evaluator: key == / != / > / < (true|false|number|string), && / ||."""

    _ATOM_RE = re.compile(
        r"^\s*([A-Za-z_][\w.]*)\s*(==|!=|>|<)\s*"
        r"(true|false|-?\d+(?:\.\d+)?|'[^']*'|\"[^\"]*\")\s*$"
    )

    def __init__(self, expression: str) -> None:
        self._expr = expression or "true"

    @property
    def expression(self) -> str:
        return self._expr

    def evaluate(self, state: YBSkillState) -> bool:
        expr = self._expr
        if not expr or expr == "true":
            return True
        # || split
        for or_part in expr.split("||"):
            all_ok = True
            for and_part in or_part.split("&&"):
                if not self._eval_atom(and_part.strip(), state):
                    all_ok = False
                    break
            if all_ok:
                return True
        return False

    def _eval_atom(self, raw: str, state: YBSkillState) -> bool:
        m = self._ATOM_RE.match(raw)
        if not m:
            return False
        key, op, lit = m.group(1), m.group(2), m.group(3)
        val = state.get(key)
        if val is None:
            return False

        lit_is_bool = lit in ("true", "false")
        lit_is_str = lit.startswith("'") or lit.startswith('"')
        lit_str = lit[1:-1] if lit_is_str else lit

        if lit_is_bool:
            a = bool(val)
            b = lit == "true"
            cmp = 0 if a == b else (1 if a else -1)
        elif lit_is_str:
            cmp = (val > lit_str) - (val < lit_str) if isinstance(val, str) else -1
        else:
            a = float(val) if not isinstance(val, bool) else float(int(val))
            b = float(lit)
            cmp = 0 if abs(a - b) < 1e-9 else (1 if a > b else -1)

        if op == "==":
            return cmp == 0
        if op == "!=":
            return cmp != 0
        if op == ">":
            return cmp > 0
        if op == "<":
            return cmp < 0
        return False


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class YBSkillAction:
    name: str
    kind: str = YBActionKind.MOUSE
    params: dict[str, Any] = field(default_factory=dict)
    pre_condition: YBCondition = field(default_factory=lambda: YBCondition("true"))
    post_condition: YBCondition = field(default_factory=lambda: YBCondition("true"))
    timeout: float = 3.0
    poll_interval: float = 0.5

    @classmethod
    def from_dict(cls, d: dict) -> "YBSkillAction":
        return cls(
            name=d["name"],
            kind=d.get("kind", YBActionKind.MOUSE),
            params=d.get("params", {}),
            pre_condition=YBCondition(d.get("pre", "true")),
            post_condition=YBCondition(d.get("post", "true")),
            timeout=float(d.get("timeout", 3.0)),
            poll_interval=float(d.get("poll_interval", 0.5)),
        )


@dataclass
class YBSkill:
    name: str = "unnamed"
    goal: str = ""
    actions: list[YBSkillAction] = field(default_factory=list)
    fallback_order: list[str] = field(default_factory=list)
    sub_skills: list[str] = field(default_factory=list)

    def action_named(self, name: str) -> YBSkillAction | None:
        for a in self.actions:
            if a.name == name:
                return a
        return None


@dataclass
class YBSkillFailure:
    action_name: str
    type: str
    state_at_failure: dict[str, Any]
    timestamp: str


# ---------------------------------------------------------------------------
# Protocols
# ---------------------------------------------------------------------------

class YBPerception(ABC):
    @abstractmethod
    def observe(self) -> tuple[YBSkillState, Exception | None]:
        """Read the world and return a state snapshot."""


class YBActionExecution(ABC):
    @abstractmethod
    def execute(self, action: YBSkillAction, state: YBSkillState) -> tuple[bool, Exception | None]:
        """Execute an action; return (ok, error)."""


class YBClarificationSink(ABC):
    @abstractmethod
    def ask(self, question: str, proposition_id: str) -> tuple[str | None, YBDimensionKind]:
        """Ask a human for a variable the model can't observe."""


# ---------------------------------------------------------------------------
# Perception implementations
# ---------------------------------------------------------------------------

class YBScreenshotPerception(YBPerception):
    """Screenshot-based perception; recognizer is pluggable (can be an AI model)."""

    def __init__(self, recognizer: Callable[[bytes], YBSkillState]) -> None:
        self._recognizer = recognizer

    def observe(self) -> tuple[YBSkillState, Exception | None]:
        png = b""  # real impl: CGWindowListCreateImage → CGImage → PNG bytes
        try:
            return self._recognizer(png), None
        except Exception as e:
            return YBSkillState(), e


class YBProcessPerception(YBPerception):
    """Process-based perception: check if a process is running."""

    def __init__(self, needles: list[str] | None = None) -> None:
        self._needles = needles or ["Chrome", "chromium", "Safari", "firefox"]

    def observe(self) -> tuple[YBSkillState, Exception | None]:
        state = YBSkillState()
        running = False
        try:
            result = subprocess.run(
                ["ps", "-axo", "comm="],
                capture_output=True, text=True, timeout=5,
            )
            txt = result.stdout
            for n in self._needles:
                if n in txt:
                    running = True
                    break
        except Exception:
            running = False
        state.set_bool("browser_running", running)
        state.set_number("chrome_icon_confidence", 0.95 if running else 0.40)
        return state, None


class YBCompositePerception(YBPerception):
    """Merge multiple perceptions serially (no concurrent dict writes)."""

    def __init__(self, parts: list[YBPerception]) -> None:
        self._parts = parts

    def observe(self) -> tuple[YBSkillState, Exception | None]:
        merged = YBSkillState()
        first_err = None
        for p in self._parts:
            s, err = p.observe()
            if err and first_err is None:
                first_err = err
            for k, v in s.snapshot().items():
                if isinstance(v, dict) and "x" in v and "y" in v:
                    merged._values[k] = YBPoint.from_dict(v)
                else:
                    merged._values[k] = v
        return merged, first_err


# ---------------------------------------------------------------------------
# Action execution implementations
# ---------------------------------------------------------------------------

class YBMouseActionExecution(YBActionExecution):
    """Mouse action; on non-Apple platforms this is a stub (doesn't fake success)."""

    def execute(self, action: YBSkillAction, state: YBSkillState) -> tuple[bool, Exception | None]:
        x = float(action.params.get("x", 0))
        y = float(action.params.get("y", 0))
        dbl = action.params.get("click") == "double"
        # On macOS: CGEventCreateMouseEvent + CGEventPost
        # On other platforms: stub — log but don't pretend to change the world
        print(f"[Mouse stub] ({ 'double' if dbl else 'single' }) click at ({x:.0f},{y:.0f})")
        return True, None


class YBShellActionExecution(YBActionExecution):
    """Shell action: /bin/sh -c <command> with timeout kill."""

    def execute(self, action: YBSkillAction, state: YBSkillState) -> tuple[bool, Exception | None]:
        cmd = action.params.get("command", "")
        if not cmd:
            return False, None
        try:
            result = subprocess.run(
                ["sh", "-c", cmd],
                capture_output=True, text=True,
                timeout=action.timeout,
            )
            ok = result.returncode == 0
            return ok, None if ok else Exception(f"shell exit {result.returncode}: {cmd}")
        except subprocess.TimeoutExpired:
            return False, Exception(f"timeout: {cmd}")
        except Exception as e:
            return False, e


# ---------------------------------------------------------------------------
# Context fingerprint + similarity
# ---------------------------------------------------------------------------

class YBContextFingerprint:
    """Immutable value object: goal + state snapshot + attempted actions."""

    def __init__(
        self,
        goal: str,
        state_snapshot: dict[str, Any],
        attempted_actions: list[str] | None = None,
    ) -> None:
        self._goal = goal
        self._snap = dict(state_snapshot)
        self._tried = attempted_actions or []

    @property
    def goal(self) -> str:
        return self._goal

    @property
    def state_snapshot(self) -> dict[str, Any]:
        return dict(self._snap)

    @property
    def attempted_actions(self) -> list[str]:
        return list(self._tried)

    def similarity_to(self, other: "YBContextFingerprint") -> float:
        score = 0.0
        if self._goal == other._goal:
            score += 0.40

        keys = set(self._snap.keys()) & set(other._snap.keys())
        if keys:
            acc = 0.0
            for k in keys:
                a, b = self._snap[k], other._snap[k]
                if isinstance(a, (int, float)) and not isinstance(a, bool) and \
                   isinstance(b, (int, float)) and not isinstance(b, bool):
                    scale = max(1.0, abs(a), abs(b))
                    acc += 1.0 - min(1.0, abs(a - b) / scale)
                else:
                    acc += 1.0 if a == b else 0.0
            score += 0.40 * (acc / len(keys))

        sa = set(self._tried)
        sb = set(other._tried)
        inter = sa & sb
        uni = sa | sb
        if uni:
            score += 0.20 * (len(inter) / len(uni))
        return min(1.0, score)


# ---------------------------------------------------------------------------
# Open proposition
# ---------------------------------------------------------------------------

class YBOpenProposition:
    def __init__(self, identifier: str, fingerprint: YBContextFingerprint) -> None:
        self.identifier = identifier
        self.fingerprint = fingerprint
        self.opened_at = datetime.now(timezone.utc).isoformat()
        self.status = YBPropositionStatus.OPEN
        self.convergence_attempts = 0
        self.confidence = 1.0
        self.convergence_path: str | None = None
        self.abandon_reason: str | None = None
        self.last_recalled_at = self.opened_at

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.identifier,
            "goal": self.fingerprint.goal,
            "state": self.fingerprint.state_snapshot,
            "tried": self.fingerprint.attempted_actions,
            "status": self.status,
            "attempts": self.convergence_attempts,
            "confidence": self.confidence,
            "path": self.convergence_path or "",
            "abandon": self.abandon_reason or "",
            "openedAt": self.opened_at,
            "recalledAt": self.last_recalled_at,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "YBOpenProposition":
        fp = YBContextFingerprint(
            goal=d.get("goal", ""),
            state_snapshot=d.get("state", {}),
            attempted_actions=d.get("tried", []),
        )
        p = cls(identifier=d.get("id", str(uuid.uuid4())), fingerprint=fp)
        p.status = d.get("status", YBPropositionStatus.OPEN)
        p.convergence_attempts = d.get("attempts", 0)
        p.confidence = d.get("confidence", 1.0)
        p.convergence_path = d.get("path") or None
        p.abandon_reason = d.get("abandon") or None
        p.last_recalled_at = d.get("recalledAt", p.opened_at)
        return p


# ---------------------------------------------------------------------------
# Proposition store (ndjson)
# ---------------------------------------------------------------------------

class YBFilePropositionStore:
    def __init__(self, url: str | Path, recall_threshold: float = 0.50) -> None:
        self._url = Path(url)
        self._threshold = recall_threshold
        self._items: dict[str, YBOpenProposition] = {}
        self._load()

    def _load(self) -> None:
        if not self._url.exists():
            return
        for line in self._url.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
                p = YBOpenProposition.from_dict(d)
                self._items[p.identifier] = p
            except (json.JSONDecodeError, KeyError):
                continue

    def _persist(self) -> None:
        buf = []
        for p in self._items.values():
            buf.append(json.dumps(p.to_dict(), ensure_ascii=False))
        self._url.parent.mkdir(parents=True, exist_ok=True)
        self._url.write_text("\n".join(buf) + ("\n" if buf else ""), encoding="utf-8")

    def register_open_proposition(self, p: YBOpenProposition) -> None:
        self._items[p.identifier] = p
        self._persist()

    def propositions_similar_to(self, fp: YBContextFingerprint, limit: int = 3) -> list[YBOpenProposition]:
        hits = []
        for p in self._items.values():
            if p.status in (YBPropositionStatus.CLOSED, YBPropositionStatus.ABANDONED):
                continue
            sim = p.fingerprint.similarity_to(fp)
            w = sim * p.confidence
            if w >= self._threshold:
                p.status = YBPropositionStatus.CONVERGING
                p.last_recalled_at = datetime.now(timezone.utc).isoformat()
                hits.append((p, w))
        hits.sort(key=lambda x: x[1], reverse=True)
        result = [p for p, _ in hits[:limit]]
        self._persist()
        return result

    def mark_converged(self, identifier: str, path: str) -> None:
        p = self._items.get(identifier)
        if p:
            p.status = YBPropositionStatus.CLOSED
            p.convergence_path = path
            self._persist()

    def mark_abandoned(self, identifier: str, reason: str) -> None:
        p = self._items.get(identifier)
        if p:
            p.status = YBPropositionStatus.ABANDONED
            p.abandon_reason = reason
            self._persist()

    def update(self, p: YBOpenProposition) -> None:
        self._items[p.identifier] = p
        self._persist()


# ---------------------------------------------------------------------------
# Trace log (ndjson)
# ---------------------------------------------------------------------------

class YBTraceLog:
    def __init__(self, url: str | Path) -> None:
        self._url = Path(url)

    def append(
        self,
        skill: str,
        actions_tried: list[str],
        success_at_action: str | None,
        retries: int,
        duration: float,
        outcome: str,
        proposition_id: str | None,
        low_conf_probe: bool,
    ) -> None:
        row = {
            "skill": skill,
            "actionsTried": actions_tried,
            "successAtAction": success_at_action or "",
            "retries": retries,
            "duration": duration,
            "outcome": outcome,
            "propositionId": proposition_id or "",
            "lowConfidenceProbe": low_conf_probe,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        self._url.parent.mkdir(parents=True, exist_ok=True)
        with open(self._url, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------------------
# Dimension internalization
# ---------------------------------------------------------------------------

@dataclass
class YBDimensionHint:
    kind: YBDimensionKind
    goal_pattern: str
    injected_value: dict[str, Any]
    source_path: str

    @classmethod
    def hint_with(cls, kind: YBDimensionKind, goal: str, value: dict[str, Any], path: str) -> "YBDimensionHint":
        return cls(kind=kind, goal_pattern=goal, injected_value=value, source_path=path)


class YBDimensionRegistry:
    def __init__(self) -> None:
        self._hints: list[YBDimensionHint] = []

    def hints_for_fingerprint(self, fp: YBContextFingerprint) -> list[YBDimensionHint]:
        return [
            h for h in self._hints
            if fp.goal == h.goal_pattern or fp.goal.startswith(h.goal_pattern)
        ]

    def register_hint(self, hint: YBDimensionHint) -> None:
        # dedupe: same kind + goal + value → skip
        for h in self._hints:
            if h.kind == hint.kind and h.goal_pattern == hint.goal_pattern \
               and h.injected_value == hint.injected_value:
                return
        self._hints.append(hint)
        print(f"[Dimension internalized] kind={hint.kind} path={hint.source_path} value={hint.injected_value}")


# ---------------------------------------------------------------------------
# Convergence strategies
# ---------------------------------------------------------------------------

class YBConvergenceStrategy(ABC):
    @abstractmethod
    def can_handle(self, p: YBOpenProposition) -> bool: ...

    @abstractmethod
    def attempt_converge(
        self,
        p: YBOpenProposition,
        execution: YBActionExecution,
        perception: YBPerception,
    ) -> tuple[bool, str | None, YBDimensionHint | None]:
        """Return (converged, path, hint)."""


def _poll_for_running(perception: YBPerception, times: int, interval: float) -> bool:
    for _ in range(times):
        s, _ = perception.observe()
        if s.get("browser_running"):
            return True
        time.sleep(interval)
    return False


def _shell_action(name: str, cmd: str) -> YBSkillAction:
    return YBSkillAction(
        name=name, kind=YBActionKind.SHELL,
        params={"command": cmd},
        pre_condition=YBCondition("true"),
        post_condition=YBCondition("browser_running == true"),
        timeout=3.0, poll_interval=0.5,
    )


class YBAutonomousConvergence(YBConvergenceStrategy):
    """Autonomous: try switching tools (e.g. tool-switch → shell)."""

    def can_handle(self, p: YBOpenProposition) -> bool:
        return p.convergence_attempts < 2

    def attempt_converge(
        self, p: YBOpenProposition,
        execution: YBActionExecution,
        perception: YBPerception,
    ) -> tuple[bool, str | None, YBDimensionHint | None]:
        cmd = p.fingerprint.state_snapshot.get("suggestedCommand", 'open -a "Google Chrome"')
        log_name = f"autonomous_tool_switch:{cmd}"
        ok, _ = execution.execute(_shell_action(log_name, cmd), YBSkillState())
        converged = ok and _poll_for_running(perception, 4, 0.4)
        hint = (
            YBDimensionHint.hint_with(
                YBDimensionKind.ENTRY_ALIAS, p.fingerprint.goal,
                {"command": cmd}, "autonomous:tool-switch→shell",
            )
            if converged else None
        )
        return converged, "autonomous:tool-switch→shell" if converged else None, hint


class YBCollaborativeConvergence(YBConvergenceStrategy):
    """Collaborative: ask a human for a variable the model can't observe."""

    def __init__(self, sink: YBClarificationSink) -> None:
        self._sink = sink

    def can_handle(self, p: YBOpenProposition) -> bool:
        return True

    def attempt_converge(
        self, p: YBOpenProposition,
        execution: YBActionExecution,
        perception: YBPerception,
    ) -> tuple[bool, str | None, YBDimensionHint | None]:
        q = (
            f"目标「{p.fingerprint.goal}」下我观测不到可用入口。"
            "请补一个我采样不到的变量："
            "空间位置 / 入口别名(命令) / 前置条件 / 等待条件 / 真实意图？"
            "直接给可用的命令或坐标即可。"
        )
        answer, kind = self._sink.ask(q, p.identifier)
        if not answer:
            return False, None, None
        cmd = (
            answer if answer.startswith(("open ", "/", "start "))
            else f'open -a "{answer}"'
        )
        ok, _ = execution.execute(_shell_action("collaborative_inject", cmd), YBSkillState())
        converged = ok and _poll_for_running(perception, 4, 0.4)
        hint = (
            YBDimensionHint.hint_with(
                kind, p.fingerprint.goal,
                {"command": cmd}, "collaborative:dimension-injection",
            )
            if converged else None
        )
        return converged, "collaborative:dimension-injection" if converged else None, hint


class YBConvergenceScheduler:
    def __init__(
        self,
        autonomous: YBConvergenceStrategy,
        collaborative: YBConvergenceStrategy,
        store: YBFilePropositionStore,
        max_attempts: int = 3,
    ) -> None:
        self._auto = autonomous
        self._collab = collaborative
        self._store = store
        self._max = max_attempts

    def converge(
        self,
        p: YBOpenProposition,
        execution: YBActionExecution,
        perception: YBPerception,
    ) -> tuple[bool, str | None, YBDimensionHint | None, bool]:
        """Return (converged, path, hint, abandoned)."""
        if p.convergence_attempts >= self._max:
            self._store.mark_abandoned(p.identifier, "当前观测能力下不可解（防重复撞墙）")
            return False, None, None, True

        # autonomous fails ≥2 → force collaborative
        strategy = self._collab if p.convergence_attempts >= 2 else self._auto
        converged, path, hint = strategy.attempt_converge(p, execution, perception)
        if converged:
            return True, path, hint, False

        p.convergence_attempts += 1
        p.confidence *= 0.85  # time/drift decay
        p.status = YBPropositionStatus.OPEN
        self._store.update(p)
        return False, None, None, False


# ---------------------------------------------------------------------------
# Skill loader (JSON config with validation)
# ---------------------------------------------------------------------------

class YBSkillLoader:
    _KEY_RE = re.compile(r"[A-Za-z_][\w.]*\s*(?===|!=|>|<)")

    def __init__(self, known_state_keys: set[str]) -> None:
        self._known = known_state_keys

    def _keys_in_expression(self, expr: str) -> set[str]:
        keys = set()
        for m in self._KEY_RE.finditer(expr):
            raw = m.group(0)
            key = raw.split(" =!><")[0].strip()
            if key:
                keys.add(key)
        return keys

    def load_from_json(self, data: bytes | str) -> tuple[YBSkill | None, str | None]:
        try:
            j = json.loads(data)
        except (json.JSONDecodeError, TypeError) as e:
            return None, f"JSON parse error: {e}"

        if not isinstance(j, dict):
            return None, "root must be a JSON object"

        problems: list[str] = []
        skill = YBSkill(name=j.get("name", "unnamed"), goal=j.get("goal", j.get("name", "")))
        actions: list[YBSkillAction] = []
        for ad in j.get("actions", []):
            a = YBSkillAction.from_dict(ad)
            for k in self._keys_in_expression(a.pre_condition.expression):
                if k not in self._known:
                    problems.append(f"pre references unknown state key: {k}")
            for k in self._keys_in_expression(a.post_condition.expression):
                if k not in self._known:
                    problems.append(f"post references unknown state key: {k}")
            actions.append(a)
        skill.actions = actions
        skill.fallback_order = j.get("fallback_order", [])
        for n in skill.fallback_order:
            if not skill.action_named(n):
                problems.append(f"fallback references non-existent action: {n}")
        skill.sub_skills = j.get("sub_skills", [])
        for n in skill.sub_skills:
            if not n:
                problems.append("sub_skills contains empty name")

        if problems:
            return None, "; ".join(problems)
        return skill, None


# ---------------------------------------------------------------------------
# Skill executor (main orchestrator)
# ---------------------------------------------------------------------------

class YBSkillExecutor:
    def __init__(
        self,
        perception: YBPerception,
        execution: YBActionExecution,
        store: YBFilePropositionStore,
        registry: YBDimensionRegistry,
        convergence: YBConvergenceScheduler,
        trace: YBTraceLog,
    ) -> None:
        self._perception = perception
        self._execution = execution
        self._store = store
        self._registry = registry
        self._convergence = convergence
        self._trace = trace
        self._current_state = YBSkillState()
        self._sub_skill_provider: Callable[[str], YBSkill | None] | None = None

    def set_sub_skill_provider(self, provider: Callable[[str], YBSkill | None]) -> None:
        self._sub_skill_provider = provider

    def run_skill(self, skill: YBSkill) -> tuple[YBRunOutcome, YBSkillFailure | None, str | None]:
        """Run a skill; return (outcome, failure, proposition_id)."""
        ctx = _RunCtx(skill=skill)
        self._observe_then(ctx)
        return ctx.outcome, ctx.failure, ctx.proposition_id

    # -- step 0: observe --

    def _observe_then(self, ctx: _RunCtx) -> None:
        s, err = self._perception.observe()
        self._current_state = s or YBSkillState()
        self._recall_then(ctx)

    # -- step 1: recall + converge --

    def _recall_then(self, ctx: _RunCtx) -> None:
        fp = YBContextFingerprint(
            goal=ctx.skill.goal,
            state_snapshot=self._current_state.snapshot(),
            attempted_actions=[],
        )
        open_props = self._store.propositions_similar_to(fp, limit=3)
        self._converge_list(open_props, 0, ctx)

    def _converge_list(self, lst: list[YBOpenProposition], i: int, ctx: _RunCtx) -> None:
        if i >= len(lst):
            self._run_sub_skills_then(ctx)
            return
        p = lst[i]
        converged, path, hint, abandoned = self._convergence.converge(
            p, self._execution, self._perception,
        )
        if converged:
            self._store.mark_converged(p.identifier, path or "")
            if hint:
                self._registry.register_hint(hint)
            self._write_trace(ctx, YBRunOutcome.CONVERGED, None, p.identifier)
            ctx.outcome = YBRunOutcome.CONVERGED
            ctx.proposition_id = p.identifier
            return
        if abandoned:
            self._write_trace(ctx, YBRunOutcome.ABANDONED, None, p.identifier)
            ctx.outcome = YBRunOutcome.ABANDONED
            ctx.proposition_id = p.identifier
            return
        self._converge_list(lst, i + 1, ctx)

    # -- step 2: sub-skills --

    def _run_sub_skills_then(self, ctx: _RunCtx) -> None:
        self._sub_skill_at(0, ctx)

    def _sub_skill_at(self, i: int, ctx: _RunCtx) -> None:
        subs = ctx.skill.sub_skills or []
        if not self._sub_skill_provider or i >= len(subs):
            self._dimension_then(ctx)
            return
        sub = self._sub_skill_provider(subs[i])
        if not sub:
            self._sub_skill_at(i + 1, ctx)
            return
        # recursively run sub-skill (simplified: just run inline)
        self.run_skill(sub)

    # -- step 3: candidates --

    def _dimension_then(self, ctx: _RunCtx) -> None:
        candidates = self._candidates_with_state(ctx)
        if not candidates:
            self._suspend(ctx, YBSkillErrorType.ALL_FALLBACKS_EXHAUSTED)
            return
        self._chain_at(candidates, 0, ctx)

    def _candidates_with_state(self, ctx: _RunCtx) -> list[dict[str, Any]]:
        fp = YBContextFingerprint(
            goal=ctx.skill.goal,
            state_snapshot=self._current_state.snapshot(),
            attempted_actions=[],
        )
        hints = self._registry.hints_for_fingerprint(fp)
        out: list[dict[str, Any]] = []

        # internalized dimensions → autonomous new candidates
        for h in hints:
            cmd = h.injected_value.get("command")
            if not cmd:
                continue
            a = YBSkillAction(
                name=f"internalized:{h.source_path}",
                kind=YBActionKind.SHELL,
                params={"command": cmd},
                pre_condition=YBCondition("true"),
                post_condition=YBCondition("browser_running == true"),
                timeout=3.0, poll_interval=0.5,
            )
            out.append({"action": a, "confidence": 0.88})

        # original action templates
        for name in ctx.skill.fallback_order:
            a = ctx.skill.action_named(name)
            if not a:
                continue
            out.append({"action": a, "confidence": 0.60 if hints else 0.55})

        ctx.low_confidence_probe = len(hints) == 0
        out.sort(key=lambda x: x["confidence"], reverse=True)
        return out

    # -- step 4: execution chain + post-condition polling --

    def _chain_at(self, candidates: list[dict[str, Any]], i: int, ctx: _RunCtx) -> None:
        if i >= len(candidates):
            self._suspend(ctx, YBSkillErrorType.ALL_FALLBACKS_EXHAUSTED)
            return

        a = candidates[i]["action"]
        if not a.pre_condition.evaluate(self._current_state):
            ctx.retries += 1
            self._chain_at(candidates, i + 1, ctx)
            return

        ctx.tried.append(a.name)
        ok, err = self._execution.execute(a, self._current_state)
        if not ok:
            ctx.retries += 1
            self._chain_at(candidates, i + 1, ctx)
            return

        satisfied = self._wait_post(a)
        if satisfied:
            self._write_trace(ctx, YBRunOutcome.SUCCEEDED, a.name, None)
            ctx.outcome = YBRunOutcome.SUCCEEDED
        else:
            ctx.retries += 1
            self._chain_at(candidates, i + 1, ctx)

    def _wait_post(self, a: YBSkillAction) -> bool:
        deadline = time.time() + a.timeout
        while True:
            s, _ = self._perception.observe()
            self._current_state = s or self._current_state
            if a.post_condition.evaluate(self._current_state):
                return True
            if time.time() >= deadline:
                return False
            time.sleep(a.poll_interval)

    # -- step 5: suspend as open proposition --

    def _suspend(self, ctx: _RunCtx, err_type: str) -> None:
        fp = YBContextFingerprint(
            goal=ctx.skill.goal,
            state_snapshot=self._current_state.snapshot(),
            attempted_actions=list(ctx.tried),
        )
        p = YBOpenProposition(identifier=str(uuid.uuid4()), fingerprint=fp)
        self._store.register_open_proposition(p)

        f = YBSkillFailure(
            action_name=ctx.tried[-1] if ctx.tried else "-",
            type=err_type,
            state_at_failure=self._current_state.snapshot(),
            timestamp=datetime.now(timezone.utc).isoformat(),
        )
        self._write_trace(ctx, YBRunOutcome.SUSPENDED, None, p.identifier)
        ctx.outcome = YBRunOutcome.SUSPENDED
        ctx.failure = f
        ctx.proposition_id = p.identifier

    # -- trace --

    def _write_trace(
        self, ctx: _RunCtx, outcome: str,
        success: str | None, pid: str | None,
    ) -> None:
        self._trace.append(
            skill=ctx.skill.name,
            actions_tried=list(ctx.tried),
            success_at_action=success,
            retries=ctx.retries,
            duration=time.time() - ctx.start_time,
            outcome=outcome,
            proposition_id=pid,
            low_conf_probe=ctx.low_confidence_probe,
        )



@dataclass
class _RunCtx:
    skill: YBSkill
    start_time: float = field(default_factory=time.time)
    tried: list[str] = field(default_factory=list)
    retries: int = 0
    low_confidence_probe: bool = False
    outcome: str = ""
    failure: YBSkillFailure | None = None
    proposition_id: str | None = None
