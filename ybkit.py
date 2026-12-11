"""
YBSkillKit — Skill execution + proposition-based convergence framework.

Python port of the Objective-C prototype (YBSkillKit.m / YBSkillExecutor.m).
Architecture is domain-agnostic: swap Perception / ActionExecution / Synthesizer
implementations to apply to any field (ops self-healing, debug agent, RPA, ...).

Core loop:
  try → fail → suspend as OpenProposition (with fingerprint)
  → similar scenario recalls it → autonomous / collaborative convergence
  → a child BEHAVIOR is spawned (policy + verify) and internalized
  → next time its policy generates the candidate autonomously

Design note (matches the two-module model):
  Perception module (LLM agent) observes and executes.
  Behavior module (YBBehavior) owns "what to do" (policy) and "how to judge"
  (verify), and owns the meta-rule (spawn) that grows child behaviors.
  A YBSkill JSON is DATA consumed by a behavior — it is not the behavior itself.
"""

from __future__ import annotations

import inspect
import json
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

class YBBehaviorStatus:
    """A synthesized child behavior is a HYPOTHESIS until reality verifies it.
    Synthesized ≠ correct: some get converged, some stay pending verification.
    """
    PROVISIONAL = "provisional"  # just co-synthesized, not yet confirmed by reality
    VERIFIED = "verified"        # executed + verify() passed -> reusable
    REJECTED = "rejected"        # verification failed -> decayed, waits for recall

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
# Helpers
# ---------------------------------------------------------------------------

_KEY_RE = re.compile(r"[A-Za-z_][\w.]*\s*(?===|!=|>=|<=|>|<)")

def _keys_in_expression(expr: str) -> set[str]:
    keys: set[str] = set()
    for m in _KEY_RE.finditer(expr or ""):
        key = re.split(r"\s*(?:==|!=|>=|<=|>|<)", m.group(0))[0].strip()
        if key:
            keys.add(key)
    return keys


def _guard_from_state(state: YBSkillState, max_keys: int = 2) -> str:
    """Derive an environment guard from a state snapshot.

    Uses a few scalar keys (excluding goal-outcome keys) so that a behavior
    branch can bind to the environment it succeeded in, e.g.
    `browser_which == 2` for the Edge environment. Returns "true" if nothing
    suitable is available.
    """
    if state is None:
        return "true"
    snap = state.snapshot()
    exclude = {"browser_running", "registration_succeeded", "on_registration_page"}
    parts: list[str] = []
    for k, v in snap.items():
        if k in exclude:
            continue
        if isinstance(v, bool):
            continue
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            parts.append(f"{k} == {int(v) if float(v).is_integer() else v}")
        elif isinstance(v, str):
            parts.append(f"{k} == '{v}'")
        if len(parts) >= max_keys:
            break
    return " && ".join(parts) if parts else "true"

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
    """Mutable key-value state; perception writes, conditions read."""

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
            out[k] = v.to_dict() if isinstance(v, YBPoint) else v
        return out

    def __repr__(self) -> str:
        return f"YBSkillState({self._values})"


class YBCondition:
    """Expression evaluator: key == / != / > / < (true|false|number|string), && / ||."""

    _ATOM_RE = re.compile(
        r"^\s*([A-Za-z_][\w.]*)\s*(==|!=|>=|<=|>|<)\s*"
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

        if op == "==": return cmp == 0
        if op == "!=": return cmp != 0
        if op == ">=": return cmp >= 0
        if op == "<=": return cmp <= 0
        if op == ">": return cmp > 0
        if op == "<": return cmp < 0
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
    """Data only. A behavior consumes it; the skill itself makes no decisions."""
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


@dataclass
class YBBehaviorCandidate:
    """One action a behavior proposes, with its reason and confidence.
    `branch` identifies which internal variant proposed it, so convergence can
    promote/reject exactly that branch rather than the whole behavior.
    """
    action: YBSkillAction
    reason: str
    confidence: float
    behavior: "YBBehavior | None" = None
    branch: "YBBehaviorBranch | None" = None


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
    def ask(self, question: str, proposition_id: str) -> dict[str, Any] | tuple | None:
        """Ask for a BEHAVIOR SEED the perception module cannot synthesize itself."""


class YBBehaviorSynthesizer(ABC):
    """Implemented by the perception module (LLM agent).

    The LLM proposes CANDIDATE SEEDS only — it does not decide the behavior's
    form. The behavior module compiles each seed via spawn() into a PROVISIONAL
    child behavior. Only after real execution + verify() does it become VERIFIED.
    This is a two-module cooperation: LLM supplies content, behavior supplies form.

    Return [] / None when nothing can be synthesized → framework asks a human.
    """

    @abstractmethod
    def synthesize(
        self,
        p: "YBOpenProposition",
        state: YBSkillState,
        behavior: "YBBehavior",
        feedback: "YBSynthesisFeedback | None" = None,
    ) -> list[dict[str, Any]] | dict[str, Any] | None:
        """Return one or more behavior seeds (dicts), NOT finished behaviors.

        `feedback` is reality's verdict on earlier guesses for this proposition.
        A perception module that USES it stops repeating rejected hypotheses —
        that is the difference between "guess + verify" and blind trial-and-error.
        Implementations may omit the parameter (legacy 3-arg signatures still work).
        """


def _invoke_synthesize(syn, p, state, behavior, feedback):
    """Call synthesize with feedback when the implementation accepts it;
    fall back to the legacy 3-arg call otherwise (backward compatible)."""
    if syn is None:
        return None
    try:
        params = inspect.signature(syn.synthesize).parameters
        accepts_feedback = "feedback" in params or any(
            v.kind == inspect.Parameter.VAR_KEYWORD for v in params.values()
        )
    except (TypeError, ValueError):
        accepts_feedback = False
    if accepts_feedback:
        return syn.synthesize(p, state, behavior, feedback)
    return syn.synthesize(p, state, behavior)


# ---------------------------------------------------------------------------
# Perception implementations
# ---------------------------------------------------------------------------

class YBScreenshotPerception(YBPerception):
    def __init__(self, recognizer: Callable[[bytes], YBSkillState]) -> None:
        self._recognizer = recognizer

    def observe(self) -> tuple[YBSkillState, Exception | None]:
        png = b""
        try:
            return self._recognizer(png), None
        except Exception as e:
            return YBSkillState(), e


class YBProcessPerception(YBPerception):
    def __init__(self, needles: list[str] | None = None) -> None:
        self._needles = needles or ["Chrome", "chromium", "Safari", "firefox"]

    def observe(self) -> tuple[YBSkillState, Exception | None]:
        state = YBSkillState()
        running = False
        try:
            result = subprocess.run(
                ["ps", "-axo", "comm="], capture_output=True, text=True, timeout=5,
            )
            for n in self._needles:
                if n in result.stdout:
                    running = True
                    break
        except Exception:
            running = False
        state.set_bool("browser_running", running)
        state.set_number("chrome_icon_confidence", 0.95 if running else 0.40)
        return state, None


class YBCompositePerception(YBPerception):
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
                merged._values[k] = YBPoint.from_dict(v) if isinstance(v, dict) and "x" in v and "y" in v else v
        return merged, first_err


# ---------------------------------------------------------------------------
# Action execution implementations
# ---------------------------------------------------------------------------

class YBMouseActionExecution(YBActionExecution):
    def execute(self, action: YBSkillAction, state: YBSkillState) -> tuple[bool, Exception | None]:
        x = float(action.params.get("x", 0))
        y = float(action.params.get("y", 0))
        dbl = action.params.get("click") == "double"
        print(f"[Mouse stub] ({'double' if dbl else 'single'}) click at ({x:.0f},{y:.0f})")
        return True, None


class YBShellActionExecution(YBActionExecution):
    def execute(self, action: YBSkillAction, state: YBSkillState) -> tuple[bool, Exception | None]:
        cmd = action.params.get("command", "")
        if not cmd:
            return False, None
        try:
            result = subprocess.run(
                ["sh", "-c", cmd], capture_output=True, text=True, timeout=action.timeout,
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
    def __init__(self, goal: str, state_snapshot: dict[str, Any], attempted_actions: list[str] | None = None) -> None:
        self._goal = goal
        self._snap = dict(state_snapshot)
        self._tried = attempted_actions or []

    @property
    def goal(self) -> str: return self._goal
    @property
    def state_snapshot(self) -> dict[str, Any]: return dict(self._snap)
    @property
    def attempted_actions(self) -> list[str]: return list(self._tried)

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
        sa, sb = set(self._tried), set(other._tried)
        uni = sa | sb
        if uni:
            score += 0.20 * (len(sa & sb) / len(uni))
        return min(1.0, score)


# ---------------------------------------------------------------------------
# Reality feedback — the missing half of "guess + verify"
# ---------------------------------------------------------------------------

class YBFailureKind:
    EXECUTION_FAILED = "execution_failed"      # the action itself could not run
    VERIFY_UNSATISFIED = "verify_unsatisfied"  # it ran, but reality failed the criterion


@dataclass
class YBFeedbackItem:
    """One rejected hypothesis, recorded by reality. A hallucination that was
    put to the test and failed — kept so the next guess does not repeat it."""
    action_params: dict[str, Any]
    verify_expr: str
    failure_kind: str
    source_path: str = ""
    observation: dict[str, Any] = field(default_factory=dict)
    note: str = ""

    def signature(self) -> str:
        """Stable identity of the action, so a guess can be recognized as 'tried'."""
        return json.dumps(self.action_params, sort_keys=True, ensure_ascii=False)

    def command(self) -> str | None:
        return self.action_params.get("command")

    def to_dict(self) -> dict[str, Any]:
        return {
            "actionParams": self.action_params, "verifyExpr": self.verify_expr,
            "failure": self.failure_kind, "source": self.source_path,
            "observation": self.observation, "note": self.note,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "YBFeedbackItem":
        return cls(
            action_params=d.get("actionParams", {}), verify_expr=d.get("verifyExpr", ""),
            failure_kind=d.get("failure", YBFailureKind.VERIFY_UNSATISFIED),
            source_path=d.get("source", ""), observation=d.get("observation", {}),
            note=d.get("note", ""),
        )


class YBSynthesisFeedback:
    """Accumulated reality feedback for one proposition. Passed to the NEXT
    synthesize() so the perception module guesses with direction instead of
    blindly repeating a rejected hypothesis."""

    def __init__(self, items: list[YBFeedbackItem] | None = None) -> None:
        self.items: list[YBFeedbackItem] = list(items or [])

    def add(self, item: YBFeedbackItem) -> None:
        # de-duplicate by action signature: same guess failing twice is one lesson
        if any(i.signature() == item.signature() for i in self.items):
            return
        self.items.append(item)

    def rejected_signatures(self) -> set[str]:
        return {i.signature() for i in self.items}

    def rejected_commands(self) -> list[str]:
        return [c for i in self.items if (c := i.command())]

    def has_tried(self, action_params: dict[str, Any]) -> bool:
        sig = json.dumps(action_params, sort_keys=True, ensure_ascii=False)
        return sig in self.rejected_signatures()

    def last_observation(self) -> dict[str, Any]:
        return self.items[-1].observation if self.items else {}

    def summary(self) -> str:
        """Compact, LLM-readable digest of what reality already ruled out."""
        if not self.items:
            return "（无实证反馈：这是第一次尝试）"
        lines = [f"已有 {len(self.items)} 个假设被现实驳回，请勿重复："]
        for i in self.items:
            cmd = i.command() or i.signature()
            kind = "执行失败" if i.failure_kind == YBFailureKind.EXECUTION_FAILED else "执行了但未满足判据"
            lines.append(f"  - {cmd}  [{kind}] 判据={i.verify_expr}")
        obs = self.last_observation()
        if obs:
            lines.append(f"  最近一次驳回时的观测: {obs}")
        return "\n".join(lines)

    def to_dicts(self) -> list[dict[str, Any]]:
        return [i.to_dict() for i in self.items]

    @classmethod
    def from_dicts(cls, rows: list[dict[str, Any]]) -> "YBSynthesisFeedback":
        return cls([YBFeedbackItem.from_dict(r) for r in rows or []])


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
        self.feedback = YBSynthesisFeedback()  # reality's verdicts travel with the proposition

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
            "feedback": self.feedback.to_dicts(),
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
        p.feedback = YBSynthesisFeedback.from_dicts(d.get("feedback", []))
        return p


# ---------------------------------------------------------------------------
# Proposition store (ndjson). Query has no side effects; recall is explicit.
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
        buf = [json.dumps(p.to_dict(), ensure_ascii=False) for p in self._items.values()]
        self._url.parent.mkdir(parents=True, exist_ok=True)
        self._url.write_text("\n".join(buf) + ("\n" if buf else ""), encoding="utf-8")

    def register_open_proposition(self, p: YBOpenProposition) -> None:
        self._items[p.identifier] = p
        self._persist()

    def propositions_similar_to(self, fp: YBContextFingerprint, limit: int = 3) -> list[YBOpenProposition]:
        """Pure query: no status mutation here."""
        hits: list[tuple[YBOpenProposition, float]] = []
        for p in self._items.values():
            if p.status in (YBPropositionStatus.CLOSED, YBPropositionStatus.ABANDONED):
                continue
            w = p.fingerprint.similarity_to(fp) * p.confidence
            if w >= self._threshold:
                hits.append((p, w))
        hits.sort(key=lambda x: x[1], reverse=True)
        return [p for p, _ in hits[:limit]]

    def mark_recalled(self, identifier: str) -> None:
        p = self._items.get(identifier)
        if p:
            p.last_recalled_at = datetime.now(timezone.utc).isoformat()
            self._persist()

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

    def append(self, skill: str, actions_tried: list[str], success_at_action: str | None,
               retries: int, duration: float, outcome: str, proposition_id: str | None,
               low_conf_probe: bool) -> None:
        row = {
            "skill": skill, "actionsTried": actions_tried,
            "successAtAction": success_at_action or "", "retries": retries,
            "duration": duration, "outcome": outcome,
            "propositionId": proposition_id or "", "lowConfidenceProbe": low_conf_probe,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        self._url.parent.mkdir(parents=True, exist_ok=True)
        with open(self._url, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------------------
# Dimension hints (seed shape kept as data; behaviors are what get registered)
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


# ---------------------------------------------------------------------------
# Behavior module: policy + verify + spawn (the meta-rule)
# ---------------------------------------------------------------------------

class YBBehavior(ABC):
    """A behavior owns both 'what to do' (policy) and 'how to judge success'
    (verify), plus the meta-rule (spawn) that turns a seed into a child behavior.
    """

    def __init__(self, intent: str, source_path: str = "skill:base") -> None:
        self.intent = intent
        self.source_path = source_path

    @property
    @abstractmethod
    def reads(self) -> set[str]:
        """State keys this behavior depends on (replaces static known_keys)."""

    @abstractmethod
    def policy(self, state: YBSkillState, skill: YBSkill | None,
               prop: "YBOpenProposition | None") -> list[YBBehaviorCandidate]:
        ...

    @abstractmethod
    def verify(self, state: YBSkillState, execution: YBActionExecution,
               perception: YBPerception) -> bool:
        """Judge success. This is a judgment rule, not a postcondition string."""

    @abstractmethod
    def verify_expression(self) -> str:
        """Goal-level success criterion, inherited by spawned children."""

    def spawn(self, seed: dict[str, Any], goal: str | None = None,
              status: str = YBBehaviorStatus.PROVISIONAL) -> "YBSeedBehavior":
        """Meta-rule: compile a structured seed into a child behavior.
        The result is PROVISIONAL by default — a hypothesis, not yet truth.
        Only reality (execution + verify) may promote it to VERIFIED.
        A seed with neither action nor verify criterion is rejected.
        """
        kind = seed.get("kind", YBDimensionKind.ENTRY_ALIAS)
        params = seed.get("action_params")
        if params is None and seed.get("answer"):
            params = {"command": seed["answer"]}
        if params is None and seed.get("command"):
            params = {"command": seed["command"]}
        # A bare command string is DATA, not a behavior. The seed must carry its
        # own judgment rule; inheriting the base verify would smuggle data in as
        # a behavior and defeat the whole point of the abstraction.
        verify_expr = seed.get("verify_expr")
        if not params or not verify_expr:
            raise ValueError(
                "behavior seed needs BOTH action_params and verify_expr "
                "(a command/procedure alone is data, not a behavior)"
            )
        branch = YBBehaviorBranch(
            name=seed.get("name", seed.get("source_path", f"variant-1")),
            action=YBSkillAction(
                name=seed.get("action_name", f"internalized:{kind}"),
                kind=seed.get("action_kind", YBActionKind.SHELL),
                params=params or {},
                pre_condition=YBCondition(seed.get("pre", "true")),
                post_condition=YBCondition(verify_expr),
                timeout=float(seed.get("timeout", 3.0)),
                poll_interval=float(seed.get("poll_interval", 0.5)),
            ),
            verify_expr=verify_expr,
            env_guard=YBCondition(seed.get("env_guard", "true")),
            status=status,
            source_path=seed.get("source_path", f"seed:{kind}"),
        )
        return YBSeedBehavior(
            intent=goal or self.intent,
            source_path=seed.get("source_path", f"seed:{kind}"),
            reads=self.reads | _keys_in_expression(verify_expr) | _keys_in_expression(branch.env_guard.expression),
            branches=[branch],
            status=status,
        )


class YBSkillBehavior(YBBehavior):
    """Initial behavior. It reads a YBSkill (data) and owns the base judgment."""

    def __init__(self, skill: YBSkill) -> None:
        super().__init__(intent=skill.goal or skill.name, source_path="skill:base")
        self._skill = skill
        keys: set[str] = set()
        for a in skill.actions:
            keys |= _keys_in_expression(a.pre_condition.expression)
            keys |= _keys_in_expression(a.post_condition.expression)
        self._reads = keys

    @property
    def reads(self) -> set[str]:
        return set(self._reads)

    def policy(self, state, skill=None, prop=None) -> list[YBBehaviorCandidate]:
        active = skill or self._skill
        conf = 0.60 if prop else 0.55
        return [
            YBBehaviorCandidate(a, f"skill:fallback:{name}", conf, self)
            for name in active.fallback_order
            if (a := active.action_named(name)) is not None
        ]

    def verify(self, state, execution, perception) -> bool:
        expr = self.verify_expression()
        return bool(expr) and YBCondition(expr).evaluate(state)

    def verify_expression(self) -> str:
        for a in self._skill.actions:
            if a.post_condition.expression and a.post_condition.expression != "true":
                return a.post_condition.expression
        return ""


@dataclass
class YBBehaviorBranch:
    """One flow variant inside a child behavior.

    A child behavior defines an intent (e.g. "登录 GitHub"); branches are the
    different ways to achieve it under different environments (home PC vs work
    PC) or successive refinements of the same flow. Each branch carries its own
    action + judgment + lifecycle status, so a new environment grows a new branch
    instead of overwriting a working one.
    """
    name: str
    action: YBSkillAction
    verify_expr: str
    env_guard: YBCondition
    status: str = YBBehaviorStatus.PROVISIONAL
    source_path: str = ""

    _CONFIDENCE = {
        YBBehaviorStatus.PROVISIONAL: 0.55,
        YBBehaviorStatus.VERIFIED: 0.88,
        YBBehaviorStatus.REJECTED: 0.25,
    }

    def matches(self, state: YBSkillState) -> bool:
        """Is this branch applicable in the current environment?"""
        return self.env_guard.evaluate(state)

    def confidence(self) -> float:
        return self._CONFIDENCE.get(self.status, 0.55)


class YBSeedBehavior(YBBehavior):
    """Child behavior = a set of flow variants (branches) sharing one intent.

    Compiled from a seed by the behavior module. Synthesized ≠ correct: every
    branch starts PROVISIONAL and only reality (execution + verify) promotes it.
    Next time the same intent appears, policy() selects the matching branch by
    environment; new environments grow a new branch → self-iteration.
    """

    def __init__(self, intent: str, source_path: str, reads: set[str],
                 branches: list[YBBehaviorBranch] | None = None,
                 status: str = YBBehaviorStatus.PROVISIONAL) -> None:
        super().__init__(intent=intent, source_path=source_path)
        self._reads = reads
        self.branches: list[YBBehaviorBranch] = branches or []
        self.status = status

    # -- compatibility: the historical single-action view is branch[0] --
    @property
    def action(self) -> YBSkillAction | None:
        return self.branches[0].action if self.branches else None

    @property
    def _verify_expr(self) -> str:
        return self.branches[0].verify_expr if self.branches else "true"

    @property
    def reads(self) -> set[str]:
        return set(self._reads)

    def policy(self, state, skill=None, prop=None) -> list[YBBehaviorCandidate]:
        """Pick the branches applicable in THIS environment, best first.
        No branch matches → empty list → caller grows a new branch for this env.
        """
        out: list[YBBehaviorCandidate] = []
        for br in self.branches:
            if br.matches(state):
                out.append(YBBehaviorCandidate(
                    br.action, f"{br.status}:{self.source_path}/{br.name}",
                    br.confidence(), self, br,
                ))
        out.sort(key=lambda c: c.confidence, reverse=True)
        return out

    def verify(self, state, execution, perception) -> bool:
        return any(YBCondition(br.verify_expr).evaluate(state) for br in self.branches)

    def verify_expression(self) -> str:
        return self.branches[0].verify_expr if self.branches else "true"

    def grow_branch(self, seed: dict[str, Any], goal: str | None = None) -> YBBehaviorBranch:
        """Iterate the child behavior: add a new flow variant from a seed.
        Used when an existing intent meets a new environment, or a proven flow
        needs a refinement — the behavior grows instead of being replaced.
        """
        params = seed.get("action_params") or ({"command": seed["answer"]} if seed.get("answer") else None)
        if params is None and seed.get("command"):
            params = {"command": seed["command"]}
        verify_expr = seed.get("verify_expr") or self.verify_expression()
        if not params or not verify_expr:
            raise ValueError("branch seed needs BOTH action_params and verify_expr")
        env_expr = seed.get("env_guard", "true")
        br = YBBehaviorBranch(
            name=seed.get("name", seed.get("source_path", f"variant-{len(self.branches)+1}")),
            action=YBSkillAction(
                name=seed.get("action_name", f"branch:{self.intent}:{len(self.branches)+1}"),
                kind=seed.get("action_kind", YBActionKind.SHELL),
                params=params,
                pre_condition=YBCondition(seed.get("pre", "true")),
                post_condition=YBCondition(verify_expr),
                timeout=float(seed.get("timeout", 3.0)),
                poll_interval=float(seed.get("poll_interval", 0.5)),
            ),
            verify_expr=verify_expr,
            env_guard=YBCondition(env_expr),
            status=seed.get("status", YBBehaviorStatus.PROVISIONAL),
            source_path=seed.get("source_path", f"branch:{self.intent}:{len(self.branches)+1}"),
        )
        self.branches.append(br)
        self._reads |= _keys_in_expression(env_expr) | _keys_in_expression(verify_expr)
        return br


class YBBehaviorRegistry:
    """Stores BEHAVIORS (policy + verify) with a lifecycle status, not commands.

    - provisional: co-synthesized by LLM + behavior module, not yet confirmed
    - verified:    reality executed + verify() passed, safe to reuse at high confidence
    - rejected:    failed verification, decayed, revived only on similar recall
    """

    def __init__(self) -> None:
        self._behaviors: list[YBBehavior] = []

    @staticmethod
    def _matches(fp: YBContextFingerprint, b: YBBehavior) -> bool:
        return fp.goal == b.intent or fp.goal.startswith(b.intent)

    def behaviors_for_fingerprint(
        self, fp: YBContextFingerprint,
        statuses: set[str] | None = None,
    ) -> list[YBBehavior]:
        statuses = statuses or {YBBehaviorStatus.VERIFIED}
        return [b for b in self._behaviors if self._matches(fp, b) and getattr(b, "status", None) in statuses]

    def provisional_for_fingerprint(self, fp: YBContextFingerprint) -> list[YBBehavior]:
        """Provisional/rejected hypotheses awaiting (re)verification."""
        return self.behaviors_for_fingerprint(
            fp, {YBBehaviorStatus.PROVISIONAL, YBBehaviorStatus.REJECTED}
        )

    def register(self, behavior: YBBehavior) -> None:
        """Register a behavior, promoting it (and all its branches) to VERIFIED.
        Call only after reality passed — synthesis alone never verifies.
        """
        sig = (behavior.intent, behavior.source_path)
        for b in self._behaviors:
            if (b.intent, b.source_path) == sig:
                self._promote_all(b)
                return
        self._behaviors.append(behavior)
        self._promote_all(behavior)

    def promote_branch(self, behavior: YBBehavior, branch: "YBBehaviorBranch") -> None:
        """Promote exactly one flow variant after it passed reality."""
        branch.status = YBBehaviorStatus.VERIFIED
        behavior.status = YBBehaviorStatus.VERIFIED
        print(f"[Branch verified] intent={behavior.intent} branch={branch.name} "
              f"env_guard={branch.env_guard.expression}")

    def reject_branch(self, behavior: YBBehavior, branch: "YBBehaviorBranch") -> None:
        """Decay exactly one failed variant. The behavior stays verified if any
        other branch is verified; otherwise it decays too and waits for recall.
        """
        branch.status = YBBehaviorStatus.REJECTED
        branches = getattr(behavior, "branches", [])
        if branches and not any(br.status == YBBehaviorStatus.VERIFIED for br in branches):
            behavior.status = YBBehaviorStatus.REJECTED
        print(f"[Branch rejected] intent={behavior.intent} branch={branch.name} "
              f"(decayed, waits for recall)")

    @staticmethod
    def _promote_all(b: YBBehavior) -> None:
        b.status = YBBehaviorStatus.VERIFIED
        for br in getattr(b, "branches", []):
            br.status = YBBehaviorStatus.VERIFIED
        action = getattr(b, "action", None)
        branches = getattr(b, "branches", [])
        print(f"[Behavior verified] intent={b.intent} path={b.source_path} "
              f"branches={len(branches)} action={action.params if action else '-'}")

    def register_provisional(self, behavior: YBBehavior) -> None:
        """Record a freshly co-synthesized hypothesis; NOT yet trusted."""
        sig = (behavior.intent, behavior.source_path)
        for b in self._behaviors:
            if (b.intent, b.source_path) == sig:
                return  # already known; keep its status
        self._behaviors.append(behavior)
        self._log(behavior, "provisional (awaiting reality)")

    def reject(self, behavior: YBBehavior) -> None:
        sig = (behavior.intent, behavior.source_path)
        for b in self._behaviors:
            if (b.intent, b.source_path) == sig:
                b.status = YBBehaviorStatus.REJECTED
                for br in getattr(b, "branches", []):
                    br.status = YBBehaviorStatus.REJECTED
                self._log(b, "rejected (decayed, waits for recall)")
                return
        behavior.status = YBBehaviorStatus.REJECTED
        for br in getattr(behavior, "branches", []):
            br.status = YBBehaviorStatus.REJECTED
        self._behaviors.append(behavior)
        self._log(behavior, "rejected (decayed, waits for recall)")

    def _log(self, b: YBBehavior, tag: str) -> None:
        action = getattr(b, "action", None)
        print(f"[Behavior {tag}] intent={b.intent} path={b.source_path} "
              f"action={action.params if action else '-'}")

    def all_with_status(self) -> list[dict[str, Any]]:
        return [{"intent": b.intent, "source": b.source_path,
                 "status": getattr(b, "status", YBBehaviorStatus.VERIFIED)}
                for b in self._behaviors]

    # Backward-compatible name used by earlier demos.
    def register_hint(self, hint: YBDimensionHint) -> None:
        br = YBBehaviorBranch(
            name=hint.source_path,
            action=YBSkillAction(
                name=f"internalized:{hint.kind}",
                kind=YBActionKind.SHELL,
                params=hint.injected_value,
                post_condition=YBCondition("true"),
            ),
            verify_expr="true",
            env_guard=YBCondition("true"),
            source_path=hint.source_path,
        )
        child = YBSeedBehavior(
            intent=hint.goal_pattern,
            source_path=hint.source_path,
            reads=set(hint.injected_value.keys()),
            branches=[br],
        )
        self.register(child)


# Compatibility alias for older imports.
YBDimensionRegistry = YBBehaviorRegistry


# ---------------------------------------------------------------------------
# Convergence strategies — domain-free, delegated to behaviors
# ---------------------------------------------------------------------------

def _poll_verify(perception: YBPerception, behavior: YBBehavior,
                 execution: YBActionExecution, times: int, interval: float) -> bool:
    """Poll perception and let the BEHAVIOR judge success — no hardcoded state key."""
    for _ in range(times):
        s, _err = perception.observe()
        if behavior.verify(s, execution, perception):
            return True
        time.sleep(interval)
    return False


class YBConvergenceStrategy(ABC):
    @abstractmethod
    def can_handle(self, p: YBOpenProposition) -> bool: ...

    @abstractmethod
    def attempt_converge(
        self, p: YBOpenProposition, execution: YBActionExecution,
        perception: YBPerception, behavior: YBBehavior,
        synthesizer: YBBehaviorSynthesizer | None,
    ) -> tuple[bool, str | None, YBBehavior | None]:
        """Return (converged, path, child_behavior)."""


class YBAutonomousConvergence(YBConvergenceStrategy):
    """Perception module tries to synthesize a child behavior on its own.
    Already-internalized behaviors take priority: that is what 'growth' means —
    the next similar scenario is handled by the child behavior, not by asking again.
    """

    def __init__(self, synthesizer: YBBehaviorSynthesizer | None = None,
                 registry: "YBBehaviorRegistry | None" = None) -> None:
        self._synthesizer = synthesizer
        self._registry = registry

    def can_handle(self, p: YBOpenProposition) -> bool:
        return p.convergence_attempts < 2

    def attempt_converge(self, p, execution, perception, behavior, synthesizer=None):
        syn = synthesizer or self._synthesizer
        state, _ = perception.observe()
        hypotheses: list[YBBehavior] = []
        new_branches: list[tuple[YBBehavior, YBBehaviorBranch]] = []

        # Step 0 — RECALL: pull previously rejected/provisional behaviors back.
        # A hypothesis that failed once is not dead; a similar scenario re-tests it.
        recalled: list[YBBehavior] = []
        if self._registry is not None:
            recalled = self._registry.provisional_for_fingerprint(p.fingerprint)
            if recalled:
                print(f"  [Recall] 召回 {len(recalled)} 个未确认子行为重新验证")

        # Step 1 — COOPERATION with FEEDBACK: the perception module receives
        # reality's verdicts from earlier rounds (p.feedback) so it can avoid
        # re-proposing hypotheses already ruled out. Content from LLM, form from
        # behavior module. Without this, "guess + verify" degrades to blind trial.
        print(f"  [Feedback] 本轮携带 {len(p.feedback.items)} 条实证反馈进入 synthesize")
        raw_seeds = _invoke_synthesize(syn, p, state, behavior, p.feedback)
        seeds: list[dict] = []
        if isinstance(raw_seeds, dict):
            seeds = [raw_seeds]
        elif isinstance(raw_seeds, list):
            seeds = raw_seeds

        # Step 2 — prioritize: VERIFIED behaviors > recalled hypotheses > fresh
        # hypotheses > base behavior.
        verified: list[YBBehavior] = []
        if self._registry is not None:
            verified = self._registry.behaviors_for_fingerprint(p.fingerprint)

        # Step 2a — ITERATION: if a proven behavior exists but none of its
        # branches match this environment, grow a new branch on it (branch on
        # the original behavior) instead of replacing it. Environment is read
        # from the seed's env_guard, or derived from the current state snapshot.
        for seed in seeds:
            env_expr = seed.get("env_guard") or _guard_from_state(state)
            target = next((b for b in verified if isinstance(b, YBSeedBehavior)), None)
            if target is not None and not any(br.matches(state) for br in target.branches):
                try:
                    seed = dict(seed)
                    seed["env_guard"] = env_expr
                    br = target.grow_branch(seed, goal=p.fingerprint.goal)
                    new_branches.append((target, br))
                    print(f"  [Iterate] 行为「{target.intent}」长出新分支 "
                          f"{br.name} (env_guard={env_expr})")
                    continue
                except ValueError as e:
                    print(f"  [Branch rejected] {e}")
            try:
                child = behavior.spawn(seed, goal=p.fingerprint.goal)
            except ValueError as e:
                print(f"  [Spawn rejected] {e}")
                continue
            hypotheses.append(child)
            if self._registry is not None:
                self._registry.register_provisional(child)

        # A suggested command in the state is DATA; compile it via the meta-rule.
        cmd = p.fingerprint.state_snapshot.get("suggestedCommand")
        if cmd:
            hypotheses.append(behavior.spawn({
                "kind": YBDimensionKind.ENTRY_ALIAS,
                "action_params": {"command": cmd},
                "verify_expr": behavior.verify_expression() or "true",
                "source_path": "autonomous:tool-switch→shell",
            }, goal=p.fingerprint.goal))

        ranked: list[YBBehavior] = []
        ranked.extend(verified)
        ranked.extend(recalled)
        ranked.extend(hypotheses)
        ranked.append(behavior)

        # Step 3 — REALITY CHECK: only execution + verify() decides correctness.
        # Every failure becomes a feedback item — distinguishing "could not run"
        # from "ran but failed the criterion". This is the record the next
        # synthesize() reads. Verified hypotheses do not pollute it.
        seen: set[int] = set()
        for b in ranked:
            if id(b) in seen:
                continue
            seen.add(id(b))
            cur, _ = perception.observe()
            cands = b.policy(cur, None, p)
            # A freshly grown branch has no candidates if its env_guard does not
            # match; include its action directly for this verification round.
            if not cands:
                for owner, br in new_branches:
                    if owner is b and br.matches(cur):
                        cands = [YBBehaviorCandidate(br.action, f"new-branch:{br.name}",
                                                     br.confidence(), b, br)]
            for cand in cands:
                ok, _err = execution.execute(cand.action, cur)
                passed = ok and _poll_verify(perception, b, execution, 4, 0.4)
                if passed:
                    if self._registry is not None:
                        if cand.branch is not None:
                            self._registry.promote_branch(b, cand.branch)
                        elif b in hypotheses:
                            self._registry.register(b)
                    return True, f"autonomous:{b.source_path}", b

                # Reality rejected this hypothesis → record the lesson.
                verify_expr = (cand.branch.verify_expr if cand.branch is not None
                               else b.verify_expression())
                obs, _ = perception.observe()
                failure_kind = (YBFailureKind.EXECUTION_FAILED if not ok
                                else YBFailureKind.VERIFY_UNSATISFIED)
                p.feedback.add(YBFeedbackItem(
                    action_params=dict(cand.action.params),
                    verify_expr=verify_expr,
                    failure_kind=failure_kind,
                    source_path=b.source_path,
                    observation=obs.snapshot(),
                    note=cand.reason,
                ))
                if self._registry is not None:
                    if cand.branch is not None:
                        self._registry.reject_branch(b, cand.branch)
                    elif b in hypotheses:
                        self._registry.reject(b)
        return False, None, None


class YBCollaborativeConvergence(YBConvergenceStrategy):
    """Ask for a BEHAVIOR SEED the perception module could not synthesize."""

    def __init__(self, sink: YBClarificationSink) -> None:
        self._sink = sink

    def can_handle(self, p: YBOpenProposition) -> bool:
        return True

    def attempt_converge(self, p, execution, perception, behavior, synthesizer=None):
        q = (
            f"目标「{p.fingerprint.goal}」下我无法自主合成新行为。"
            "请补一个行为种子：{kind, action_params, verify_expr}——"
            "只给命令字符串不构成行为，必须同时给出「怎么算成功」。\n"
            f"{p.feedback.summary()}"
        )
        seed = self._sink.ask(q, p.identifier)
        if isinstance(seed, tuple):  # legacy (answer, kind)
            answer, kind = seed
            seed = {
                "kind": kind,
                "action_params": {"command": answer},
                "verify_expr": behavior.verify_expression() or "true",
            }
        if not seed:
            return False, None, None

        child = behavior.spawn(seed, goal=p.fingerprint.goal)
        state, _ = perception.observe()
        for cand in child.policy(state, None, p):
            ok, _err = execution.execute(cand.action, state)
            if ok and _poll_verify(perception, child, execution, 4, 0.4):
                return True, f"collaborative:{child.source_path}", child
            # Human-seeded hypotheses are fallible too — reality judges them.
            obs, _ = perception.observe()
            p.feedback.add(YBFeedbackItem(
                action_params=dict(cand.action.params),
                verify_expr=child.verify_expression(),
                failure_kind=(YBFailureKind.EXECUTION_FAILED if not ok
                              else YBFailureKind.VERIFY_UNSATISFIED),
                source_path=child.source_path, observation=obs.snapshot(),
                note=cand.reason,
            ))
        return False, None, None


class YBConvergenceScheduler:
    def __init__(self, autonomous: YBConvergenceStrategy,
                 collaborative: YBConvergenceStrategy,
                 store: YBFilePropositionStore,
                 max_attempts: int = 3,
                 synthesizer: YBBehaviorSynthesizer | None = None) -> None:
        self._auto = autonomous
        self._collab = collaborative
        self._store = store
        self._max = max_attempts
        self._synth = synthesizer

    def converge(self, p, execution, perception, behavior):
        """Return (converged, path, child_behavior, abandoned)."""
        if p.convergence_attempts >= self._max:
            self._store.mark_abandoned(p.identifier, "当前观测能力下不可解（防重复撞墙）")
            return False, None, None, True

        strategy = self._collab if p.convergence_attempts >= 2 else self._auto
        converged, path, child = strategy.attempt_converge(
            p, execution, perception, behavior, self._synth,
        )
        if converged:
            return True, path, child, False

        p.convergence_attempts += 1
        p.confidence *= 0.85
        p.status = YBPropositionStatus.OPEN
        self._store.update(p)
        return False, None, None, False


# ---------------------------------------------------------------------------
# Skill loader — known keys inferred from the skill itself (no static injection)
# ---------------------------------------------------------------------------

class YBSkillLoader:
    def __init__(self, known_state_keys: set[str] | None = None) -> None:
        self._extra_known = known_state_keys or set()

    def load_from_json(self, data: bytes | str) -> tuple[YBSkill | None, str | None]:
        try:
            j = json.loads(data)
        except (json.JSONDecodeError, TypeError) as e:
            return None, f"JSON parse error: {e}"
        if not isinstance(j, dict):
            return None, "root must be a JSON object"

        problems: list[str] = []
        skill = YBSkill(name=j.get("name", "unnamed"), goal=j.get("goal", j.get("name", "")))
        inferred: set[str] = set()
        for ad in j.get("actions", []):
            a = YBSkillAction.from_dict(ad)
            inferred |= _keys_in_expression(a.pre_condition.expression)
            inferred |= _keys_in_expression(a.post_condition.expression)
            skill.actions.append(a)
        known = inferred | self._extra_known
        for a in skill.actions:
            for k in _keys_in_expression(a.pre_condition.expression):
                if k not in known:
                    problems.append(f"pre references unknown state key: {k}")
            for k in _keys_in_expression(a.post_condition.expression):
                if k not in known:
                    problems.append(f"post references unknown state key: {k}")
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
# Bootstrap — three ways the human can be present, one unified entry
# ---------------------------------------------------------------------------

class YBGuidanceCompiler(ABC):
    """Compile human GUIDANCE (natural language / structured hints) into a
    YBSkill-shaped JSON config. Implemented by the perception module (LLM):
    the human supplies intent + hints, the compiler drafts the 0th-generation
    skill data. The draft still goes through YBSkillLoader validation.
    """

    @abstractmethod
    def compile(self, guidance: str, known_state_keys: set[str] | None = None) -> str:
        """Return a skill JSON string (name/goal/actions/fallback_order/...)."""


def bootstrap_skill(
    *,
    skill_json: str | None = None,
    guidance: str | None = None,
    compiler: YBGuidanceCompiler | None = None,
    known_state_keys: set[str] | None = None,
) -> tuple[YBSkill | None, str | None, str]:
    """Unify the human's three modes of presence into one YBSkill.

    Priority (per the design):
      1. skill_json given (with or without guidance) -> use skill, ignore guidance for boot
      2. only guidance given -> compiler drafts a skill, then load it
      3. neither -> error

    Returns (skill, error, source) where source ∈ {"skill", "guidance-compiled", "none"}.
    Whichever path is taken, the result is a validated YBSkill and the rest of
    the pipeline (behavior module, convergence, internalization) is unchanged.
    """
    if skill_json is not None:
        skill, err = YBSkillLoader(known_state_keys).load_from_json(skill_json)
        return skill, err, "skill"
    if guidance is not None:
        if compiler is None:
            return None, "guidance given but no YBGuidanceCompiler provided", "none"
        draft = compiler.compile(guidance, known_state_keys)
        skill, err = YBSkillLoader(known_state_keys).load_from_json(draft)
        return skill, err, "guidance-compiled"
    return None, "neither skill_json nor guidance provided", "none"


# ---------------------------------------------------------------------------
# Skill executor — orchestration skeleton; behavior drives policy + verify
# ---------------------------------------------------------------------------

class YBSkillExecutor:
    def __init__(self, perception: YBPerception, execution: YBActionExecution,
                 store: YBFilePropositionStore, registry: YBBehaviorRegistry,
                 convergence: YBConvergenceScheduler, trace: YBTraceLog) -> None:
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

    def run_skill(self, skill: YBSkill,
                  behavior: YBBehavior | None = None) -> tuple[str, YBSkillFailure | None, str | None]:
        ctx = _RunCtx(skill=skill, behavior=behavior or YBSkillBehavior(skill))
        self._observe_then(ctx)
        return ctx.outcome, ctx.failure, ctx.proposition_id

    def _observe_then(self, ctx: _RunCtx) -> None:
        s, _err = self._perception.observe()
        self._current_state = s or YBSkillState()
        self._recall_then(ctx)

    def _recall_then(self, ctx: _RunCtx) -> None:
        fp = YBContextFingerprint(ctx.skill.goal, self._current_state.snapshot(), list(ctx.tried))
        open_props = self._store.propositions_similar_to(fp, limit=3)
        self._converge_list(open_props, 0, ctx)

    def _converge_list(self, lst: list[YBOpenProposition], i: int, ctx: _RunCtx) -> None:
        if i >= len(lst):
            self._run_sub_skills_then(ctx)
            return
        p = lst[i]
        self._store.mark_recalled(p.identifier)
        converged, path, child, abandoned = self._convergence.converge(
            p, self._execution, self._perception, ctx.behavior,
        )
        if converged:
            self._store.mark_converged(p.identifier, path or "")
            if child is not None:
                self._registry.register(child)
            self._write_trace(ctx, YBRunOutcome.CONVERGED, None, p.identifier)
            ctx.outcome, ctx.proposition_id = YBRunOutcome.CONVERGED, p.identifier
            return
        if abandoned:
            self._write_trace(ctx, YBRunOutcome.ABANDONED, None, p.identifier)
            ctx.outcome, ctx.proposition_id = YBRunOutcome.ABANDONED, p.identifier
            return
        self._converge_list(lst, i + 1, ctx)

    def _run_sub_skills_then(self, ctx: _RunCtx) -> None:
        self._sub_skill_at(0, ctx)

    def _sub_skill_at(self, i: int, ctx: _RunCtx) -> None:
        subs = ctx.skill.sub_skills or []
        if not self._sub_skill_provider or i >= len(subs):
            self._dimension_then(ctx)
            return
        sub = self._sub_skill_provider(subs[i])
        if sub is None:
            self._sub_skill_at(i + 1, ctx)
            return
        self.run_skill(sub)

    def _dimension_then(self, ctx: _RunCtx) -> None:
        candidates = self._candidates(ctx)
        if not candidates:
            self._suspend(ctx, YBSkillErrorType.ALL_FALLBACKS_EXHAUSTED)
            return
        self._chain_at(candidates, 0, ctx)

    def _candidates(self, ctx: _RunCtx) -> list[YBBehaviorCandidate]:
        fp = YBContextFingerprint(ctx.skill.goal, self._current_state.snapshot(), list(ctx.tried))
        verified = self._registry.behaviors_for_fingerprint(fp)
        recalled = self._registry.provisional_for_fingerprint(fp)  # RECALL channel
        out: list[YBBehaviorCandidate] = []
        for b in verified:
            out.extend(b.policy(self._current_state, ctx.skill, None))
        for b in recalled:
            out.extend(b.policy(self._current_state, ctx.skill, None))
        out.extend(ctx.behavior.policy(self._current_state, ctx.skill, None))
        ctx.low_confidence_probe = not (verified or recalled)
        out.sort(key=lambda c: c.confidence, reverse=True)
        return out

    def _chain_at(self, candidates: list[YBBehaviorCandidate], i: int, ctx: _RunCtx) -> None:
        if i >= len(candidates):
            self._suspend(ctx, YBSkillErrorType.ALL_FALLBACKS_EXHAUSTED)
            return
        cand = candidates[i]
        a = cand.action
        if not a.pre_condition.evaluate(self._current_state):
            ctx.retries += 1
            self._chain_at(candidates, i + 1, ctx)
            return
        ctx.tried.append(f"{cand.reason}:{a.name}")
        ok, _err = self._execution.execute(a, self._current_state)
        if not ok:
            ctx.retries += 1
            self._chain_at(candidates, i + 1, ctx)
            return
        if self._wait_post(a):
            self._write_trace(ctx, YBRunOutcome.SUCCEEDED, a.name, None)
            ctx.outcome = YBRunOutcome.SUCCEEDED
            print(f"  [Policy] chose '{a.name}' via {cand.reason} (confidence={cand.confidence})")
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

    def _suspend(self, ctx: _RunCtx, err_type: str) -> None:
        fp = YBContextFingerprint(ctx.skill.goal, self._current_state.snapshot(), list(ctx.tried))
        p = YBOpenProposition(identifier=str(uuid.uuid4()), fingerprint=fp)
        self._store.register_open_proposition(p)
        f = YBSkillFailure(
            action_name=ctx.tried[-1] if ctx.tried else "-",
            type=err_type,
            state_at_failure=self._current_state.snapshot(),
            timestamp=datetime.now(timezone.utc).isoformat(),
        )
        self._write_trace(ctx, YBRunOutcome.SUSPENDED, None, p.identifier)
        ctx.outcome, ctx.failure, ctx.proposition_id = YBRunOutcome.SUSPENDED, f, p.identifier

    def _write_trace(self, ctx: _RunCtx, outcome: str,
                     success: str | None, pid: str | None) -> None:
        self._trace.append(
            skill=ctx.skill.name, actions_tried=list(ctx.tried),
            success_at_action=success, retries=ctx.retries,
            duration=time.time() - ctx.start_time, outcome=outcome,
            proposition_id=pid, low_conf_probe=ctx.low_confidence_probe,
        )


@dataclass
class _RunCtx:
    skill: YBSkill
    behavior: YBBehavior
    start_time: float = field(default_factory=time.time)
    tried: list[str] = field(default_factory=list)
    retries: int = 0
    low_confidence_probe: bool = False
    outcome: str = ""
    failure: YBSkillFailure | None = None
    proposition_id: str | None = None
