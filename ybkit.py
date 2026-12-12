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

Hardening invariants:
  - malformed conditions fail at compile time; missing keys are diagnosable
  - environment guards never hardcode domain keys
  - proposition writes are locked, reloaded, and atomically committed
"""

from __future__ import annotations

import inspect
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

try:  # POSIX file locking
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None
try:  # Windows file locking
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None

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


class YBConditionError(ValueError):
    """Raised when a condition string cannot be parsed. A malformed criterion
    is a bug in the seed, not a false observation — fail loudly at compile time."""


def configure_utf8_output() -> None:
    """Make Chinese demo output safe on Windows GBK consoles.

    Reconfiguring an already-captured stream is harmless when it is UTF-8; on
    legacy consoles it prevents UnicodeEncodeError from killing a long run.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_KEY_RE = re.compile(r"[A-Za-z_][\w.]*\s*(?===|!=|>=|<=|>|<)")
_STRING_LIT_RE = re.compile(r"'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"")


def _quote(value: str) -> str:
    """Quote a string literal for generated guard expressions."""
    return json.dumps(value, ensure_ascii=False)

def _keys_in_expression(expr: str) -> set[str]:
    """State keys an expression reads.

    String literals are masked out first: without that, `note == 'env == prod'`
    reports a phantom `env` key, which then shows up in missing_keys() and in
    the guard-exclusion set.
    """
    keys: set[str] = set()
    masked = _STRING_LIT_RE.sub(" ", expr or "")
    for m in _KEY_RE.finditer(masked):
        key = re.split(r"\s*(?:==|!=|>=|<=|>|<)", m.group(0))[0].strip()
        if key:
            keys.add(key)
    return keys


def _seed_params(seed: dict[str, Any]) -> dict[str, Any] | None:
    """Action payload of a seed, across the shapes spawn()/grow_branch() accept.

    Raises instead of guessing: a non-object payload would reach the executor as
    a string and blow up there, after the behavior is already persisted.
    """
    params = seed.get("action_params")
    for key in ("command", "answer"):
        value = seed.get(key)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{key} must be a string, got {type(value).__name__}")
    if params is None and seed.get("answer"):
        params = {"command": seed["answer"]}
    if params is None and seed.get("command"):
        params = {"command": seed["command"]}
    if params is not None and not isinstance(params, dict):
        raise ValueError(f"action_params must be an object, got {type(params).__name__}")
    return params


def _seed_expr(seed: dict[str, Any], key: str, default: str) -> str:
    value = seed.get(key)
    if value is None:
        return default
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string expression, got {type(value).__name__}")
    return value


def _positive_number(value: Any, label: str) -> float:
    """timeout / poll_interval drive a sleep-until-deadline loop.

    0 or negative turns the loop into a busy spin on observe(); inf and nan
    never reach the deadline. All three are rejected up front.
    """
    try:
        number = float(value)
    except (TypeError, ValueError) as e:
        raise ValueError(f"{label} must be a number: {e}") from e
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{label} must be a finite positive number, got {value!r}")
    return number


def _seed_number(seed: dict[str, Any], key: str, default: float) -> float:
    # TypeError would escape the ValueError guards in both convergence
    # channels and kill the whole round.
    return _positive_number(seed.get(key, default), key)


def _seed_text(seed: dict[str, Any], key: str, default: str) -> str:
    value = seed.get(key)
    if value is None:
        return default
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string, got {type(value).__name__}")
    return value


_SEED_STATUSES = (YBBehaviorStatus.PROVISIONAL,)


def _seed_status(seed: dict[str, Any], default: str = YBBehaviorStatus.PROVISIONAL) -> str:
    """A seed may only claim to be a hypothesis.

    verified / rejected are lifecycle states that only reality (execution +
    verify) may set; a seed that could mint them would let synthesis pose as
    verification — the one thing this framework refuses.
    """
    status = seed.get("status")
    if status is None:  # absent and explicit null both mean "not claimed"
        return default
    if status not in _SEED_STATUSES:
        raise ValueError(
            f"a seed may only be {list(_SEED_STATUSES)}, got {status!r}: "
            "verified/rejected 只能由现实执行 + verify() 改变"
        )
    return status


def _record_seed_rejection(p, state, seed: dict[str, Any], note: str) -> None:
    """A rejected seed is information: whoever proposes next must see it was tried."""
    try:
        params = _seed_params(seed) or {}
    except ValueError:
        params = {}
    p.feedback.add(YBFeedbackItem(
        action_params=dict(params),
        verify_expr=str(seed.get("verify_expr") or ""),
        failure_kind=YBFailureKind.SEED_REJECTED,
        source_path=str(seed.get("source_path") or "seed"),
        observation=state.snapshot() if state is not None else {},
        note=note,
    ))


def _guard_from_state(
    state: YBSkillState | None,
    max_keys: int = 2,
    exclude: set[str] | None = None,
) -> str:
    """Derive an environment guard from a state snapshot.

    Deliberately domain-agnostic: the only keys skipped are (a) keys the caller
    declares as goal-outcome keys (taken from verify expressions) and (b) bools,
    which are almost always observations of the goal, not the environment.
    No browser/registration/HTTP key names are hardcoded here.
    """
    if state is None:
        return "true"
    excluded = set(exclude or ())
    parts: list[str] = []
    # Prefer stable types (str, int) over volatile floats (confidence scores).
    items = sorted(
        state.snapshot().items(),
        key=lambda kv: 0 if isinstance(kv[1], (str, int)) and not isinstance(kv[1], bool) else 1,
    )
    for k, v in items:
        if k in excluded or isinstance(v, bool) or v is None:
            continue
        if isinstance(v, (int, float)):
            parts.append(f"{k} == {int(v) if float(v).is_integer() else v}")
        elif isinstance(v, str):
            parts.append(f"{k} == {_quote(v)}")
        else:
            continue  # points/dicts are observations, not stable env markers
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


def _split_logic(text: str, sep: str) -> list[str]:
    """Split on && / || without splitting inside quoted string literals."""
    parts: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    while i < len(text):
        ch = text[i]
        if quote is not None:
            buf.append(ch)
            if ch == "\\" and i + 1 < len(text):
                buf.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if text.startswith(sep, i):
            parts.append("".join(buf))
            buf = []
            i += len(sep)
            continue
        buf.append(ch)
        i += 1
    if quote is not None:
        raise YBConditionError(f"unterminated string literal in condition: {text}")
    parts.append("".join(buf))
    return parts


def _decode_string_literal(lit: str) -> str:
    """Decode a string literal with consistent escape semantics.

    Both single- and double-quoted literals use the same escape rules
    (\\n → newline, \\t → tab, \\\\ → backslash, \\" → quote).  ast.literal_eval
    handles both quote types natively, so 'a\\nb' and "a\\nb" decode identically.
    """
    try:
        import ast
        return ast.literal_eval(lit)
    except (ValueError, SyntaxError):
        return lit[1:-1]


class YBCondition:
    """Expression evaluator: key == / != / >= / <= / > / < with && / ||.

    Two hardening rules matter here:
      1. Malformed expressions raise YBConditionError at construction time —
         a typo in a seed is a bug, never a silently false observation.
      2. A missing key is exposed via missing_keys()/unknown_keys and can raise
         with evaluate(strict=True). In particular `env != 'prod'` no longer
         quietly means "false because env is unknown" without a trace.
    """

    _STRING_LIT = r"'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\""
    _ATOM_RE = re.compile(
        r"^\s*([A-Za-z_][\w.]*)\s*(==|!=|>=|<=|>|<)\s*"
        r"(true|false|-?\d+(?:\.\d+)?|" + _STRING_LIT + r")\s*$"
    )

    def __init__(self, expression: str) -> None:
        self._expr = expression or "true"
        self._last_unknown_keys: set[str] = set()
        self._last_type_mismatches: set[str] = set()
        self._or_groups: list[list[str]] = self._parse(self._expr)

    @classmethod
    def _parse(cls, expression: str) -> list[list[str]]:
        if expression in ("", "true", "false"):
            return []
        groups: list[list[str]] = []
        for or_part in _split_logic(expression, "||"):
            atoms = [a.strip() for a in _split_logic(or_part, "&&")]
            if not atoms or any(not a for a in atoms):
                raise YBConditionError(f"empty operand in condition: {expression}")
            for atom in atoms:
                if not cls._ATOM_RE.match(atom):
                    raise YBConditionError(f"invalid condition atom: {atom!r}")
            groups.append(atoms)
        if not groups:
            raise YBConditionError(f"invalid condition: {expression}")
        return groups

    @property
    def expression(self) -> str:
        return self._expr

    @property
    def unknown_keys(self) -> set[str]:
        """Keys that were absent during the last evaluate() call."""
        return set(self._last_unknown_keys)

    @property
    def diagnostics(self) -> dict[str, set[str]]:
        return {
            "missing": set(self._last_unknown_keys),
            "type_mismatch": set(self._last_type_mismatches),
        }

    def missing_keys(self, state: YBSkillState) -> set[str]:
        """All keys this condition reads that the state does not carry."""
        keys: set[str] = set()
        for group in self._or_groups:
            for atom in group:
                keys |= _keys_in_expression(atom)
        return {k for k in keys if state.get(k) is None}

    def evaluate(self, state: YBSkillState, strict: bool = False) -> bool:
        self._last_unknown_keys = set()
        self._last_type_mismatches = set()
        if not self._or_groups:
            return self._expr != "false"
        any_satisfiable = False
        for group in self._or_groups:
            all_ok = True
            for atom in group:
                passed, diag = self._eval_atom(atom, state)
                if "missing" in diag:
                    self._last_unknown_keys.add(diag["missing"])
                if "type_mismatch" in diag:
                    self._last_type_mismatches.add(diag["type_mismatch"])
                if not passed:
                    all_ok = False
                    break
            if all_ok:
                any_satisfiable = True
                break
        if any_satisfiable:
            return True
        if strict and self._last_unknown_keys:
            raise KeyError(
                f"condition {self._expr!r} references missing state key "
                f"{next(iter(self._last_unknown_keys))!r}"
            )
        return False

    def _eval_atom(self, raw: str, state: YBSkillState) -> tuple[bool, dict[str, str]]:
        m = self._ATOM_RE.match(raw)
        if not m:  # unreachable after _parse, but keep the guard honest
            raise YBConditionError(f"invalid condition atom: {raw!r}")
        key, op, lit = m.group(1), m.group(2), m.group(3)
        val = state.get(key)
        if val is None:
            return False, {"missing": key}

        lit_is_bool = lit in ("true", "false")
        lit_is_str = lit.startswith("'") or lit.startswith('"')
        diag: dict[str, str] = {}

        if lit_is_bool:
            if not isinstance(val, bool):
                diag["type_mismatch"] = key
                return (op == "!="), diag
            a, b = val, (lit == "true")
            cmp = 0 if a == b else (1 if a else -1)
        elif lit_is_str:
            lit_str = _decode_string_literal(lit)
            if not isinstance(val, str):
                diag["type_mismatch"] = key
                return (op == "!="), diag
            cmp = (val > lit_str) - (val < lit_str)
        else:
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                diag["type_mismatch"] = key
                return (op == "!="), diag
            a, b = float(val), float(lit)
            cmp = 0 if abs(a - b) < 1e-9 else (1 if a > b else -1)

        if op == "==": return cmp == 0, diag
        if op == "!=": return cmp != 0, diag
        if op == ">=": return cmp >= 0, diag
        if op == "<=": return cmp <= 0, diag
        if op == ">": return cmp > 0, diag
        if op == "<": return cmp < 0, diag
        return False, diag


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
        if not isinstance(d, dict):
            raise TypeError(f"action must be an object, got {type(d).__name__}")
        params = d.get("params", {})
        if not isinstance(params, dict):
            raise TypeError(f"params must be an object, got {type(params).__name__}")
        name = d["name"]
        if not isinstance(name, str) or not name:
            raise TypeError("name must be a non-empty string")
        kind = d.get("kind", YBActionKind.MOUSE)
        if not isinstance(kind, str) or not kind:
            raise TypeError("kind must be a non-empty string")
        return cls(
            name=name,
            kind=kind,
            params=params,
            pre_condition=YBCondition(d.get("pre", "true")),
            post_condition=YBCondition(d.get("post", "true")),
            timeout=_positive_number(d.get("timeout", 3.0), "timeout"),
            poll_interval=_positive_number(d.get("poll_interval", 0.5), "poll_interval"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "params": self.params,
            "pre": self.pre_condition.expression,
            "post": self.post_condition.expression,
            "timeout": self.timeout,
            "poll_interval": self.poll_interval,
        }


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

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "goal": self.goal,
            "actions": [a.to_dict() for a in self.actions],
            "fallback_order": list(self.fallback_order),
            "sub_skills": list(self.sub_skills),
        }

    @classmethod
    def from_dict(cls, d: dict) -> "YBSkill":
        return cls(
            name=d.get("name", "unnamed"),
            goal=d.get("goal", ""),
            actions=[YBSkillAction.from_dict(a) for a in d.get("actions", [])],
            fallback_order=list(d.get("fallback_order", [])),
            sub_skills=list(d.get("sub_skills", [])),
        )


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
    """Screenshot → recognizer.

    No capture backend is bundled: `capture` is required. The old one-argument
    form fed the recognizer empty bytes, and a perception that fails at observe()
    is silently ignored by the executor — so a missing capturer must fail here,
    at construction, where the caller can still see it.
    """

    def __init__(self, recognizer: Callable[[bytes], YBSkillState],
                 capture: Callable[[], bytes]) -> None:
        if capture is None:
            raise TypeError(
                "YBScreenshotPerception 需要 capture（截图来源）；"
                "只传 recognizer 会把空字节喂给识别器"
            )
        self._recognizer = recognizer
        self._capture = capture

    def observe(self) -> tuple[YBSkillState, Exception | None]:
        try:
            png = self._capture()
        except Exception as e:
            return YBSkillState(), e
        try:
            return self._recognizer(png), None
        except Exception as e:
            return YBSkillState(), e


class YBProcessPerception(YBPerception):
    """Is a process matching one of `needles` running?

    Platform-aware: `ps` on POSIX, `tasklist` on Windows. A failed probe comes
    back as an error instead of being flattened into "nothing is running".
    """

    def __init__(self, needles: list[str] | None = None) -> None:
        self._needles = [n.lower() for n in (needles or ["chrome", "chromium", "safari", "firefox"])]

    def observe(self) -> tuple[YBSkillState, Exception | None]:
        state = YBSkillState()
        state.set_bool("browser_running", False)
        state.set_number("chrome_icon_confidence", 0.40)
        try:
            listing = self._list_processes().lower()
        except Exception as e:
            return state, e
        running = any(n in listing for n in self._needles)
        state.set_bool("browser_running", running)
        state.set_number("chrome_icon_confidence", 0.95 if running else 0.40)
        return state, None

    @staticmethod
    def _list_processes() -> str:
        if os.name == "nt":
            result = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, timeout=5)
            return result.stdout.decode("utf-8", errors="replace")
        result = subprocess.run(["ps", "-axo", "comm="], capture_output=True, text=True, timeout=5)
        return result.stdout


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
    """Mouse executor. No backend is bundled: inject `click(x, y, double)`.

    Without a backend it reports failure rather than printing and claiming
    success — a stub that always returns ok lets a policy believe it clicked.
    """

    def __init__(self, click: Callable[[float, float, bool], None] | None = None) -> None:
        self._click = click

    def execute(self, action: YBSkillAction, state: YBSkillState) -> tuple[bool, Exception | None]:
        if self._click is None:
            return False, RuntimeError("YBMouseActionExecution 未注入 click（鼠标后端），无法真正点击")
        try:
            x = float(action.params.get("x", 0))
            y = float(action.params.get("y", 0))
        except (TypeError, ValueError) as e:
            return False, e
        try:
            self._click(x, y, action.params.get("click") == "double")
        except Exception as e:
            return False, e
        return True, None


class YBShellActionExecution(YBActionExecution):
    """Shell executor with a platform-aware command prefix.

    Inject `shell=` to run the same action through a test double or a custom
    interpreter; no demo needs to know which OS it is on.
    """

    def __init__(self, shell: list[str] | None = None) -> None:
        self._shell = shell or (["cmd", "/c"] if os.name == "nt" else ["sh", "-c"])

    def execute(self, action: YBSkillAction, state: YBSkillState) -> tuple[bool, Exception | None]:
        cmd = action.params.get("command", "")
        if not cmd:
            return False, None
        try:
            result = subprocess.run(
                [*self._shell, str(cmd)], capture_output=True, text=True,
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
                elif type(a) is type(b) and a == b:
                    acc += 1.0
                # else: type mismatch — score 0, consistent with _eval_atom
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
    SEED_REJECTED = "seed_rejected"            # never ran: the behavior module refused the seed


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
        lines = [f"已有 {len(self.items)} 个假设被驳回，请勿重复："]
        for i in self.items:
            cmd = i.command() or i.signature()
            if i.failure_kind == YBFailureKind.SEED_REJECTED:
                kind = "种子被行为模块拒绝，未执行"
            elif i.failure_kind == YBFailureKind.EXECUTION_FAILED:
                kind = "执行失败"
            else:
                kind = "执行了但未满足判据"
            line = f"  - {cmd}  [{kind}] 判据={i.verify_expr}"
            if i.note:
                line += f"  原因: {i.note}"
            lines.append(line)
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
        self.stagnation_count = 0  # consecutive rounds with NO new hypothesis tried
        self.collaboration_attempts = 0  # rounds that already asked a human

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
            "stagnation": self.stagnation_count,
            "collab": self.collaboration_attempts,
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
        p.stagnation_count = d.get("stagnation", 0)
        p.collaboration_attempts = d.get("collab", 0)
        return p


# ---------------------------------------------------------------------------
# Shared ndjson persistence primitives
# ---------------------------------------------------------------------------

@contextmanager
def _file_lock(url: Path, thread_lock: "threading.RLock") -> Iterator[None]:
    """Serialize access to `url` across threads (RLock) and processes (OS lock).

    The lock file sits next to the data file so every instance over the same
    path contends on the same lock.
    """
    lock_path = url.with_name(url.name + ".lock")
    with thread_lock:
        url.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a+b") as lf:
            lf.seek(0, os.SEEK_END)
            if lf.tell() == 0:
                lf.write(b"0")
                lf.flush()
            lf.seek(0)
            if fcntl is not None:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            elif msvcrt is not None:  # pragma: no cover - Windows
                msvcrt.locking(lf.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lf.seek(0)
                if fcntl is not None:
                    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
                elif msvcrt is not None:  # pragma: no cover - Windows
                    msvcrt.locking(lf.fileno(), msvcrt.LK_UNLCK, 1)


def _atomic_write_lines(url: Path, lines: list[str]) -> None:
    """Write ndjson lines through a temp file + os.replace.

    A reader either sees the previous file or the complete new one, never a
    half-written line.
    """
    tmp = url.with_name(
        f".{url.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex}.tmp"
    )
    try:
        tmp.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        os.replace(tmp, url)
    finally:
        if tmp.exists():
            tmp.unlink()


# ---------------------------------------------------------------------------
# Proposition store (ndjson). Query has no side effects; recall is explicit.
# ---------------------------------------------------------------------------

class YBFilePropositionStore:
    """ndjson proposition store with in-process + cross-process locking.

    Writes are serialized by an RLock (threads) and an OS file lock (processes),
    then committed with atomic os.replace so a reader never sees a half-written
    line. Every mutation reloads from disk first, so two store instances over
    the same file cannot silently overwrite each other's feedback.
    """

    def __init__(self, url: str | Path, recall_threshold: float = 0.50) -> None:
        self._url = Path(url)
        self._threshold = recall_threshold
        self._items: dict[str, YBOpenProposition] = {}
        self._thread_lock = threading.RLock()
        with self._locked():
            self._load_locked()

    @contextmanager
    def _locked(self) -> Iterator[None]:
        with _file_lock(self._url, self._thread_lock):
            yield

    def _load_locked(self) -> None:
        loaded: dict[str, YBOpenProposition] = {}
        if self._url.exists():
            for line in self._url.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    p = YBOpenProposition.from_dict(json.loads(line))
                    loaded[p.identifier] = p
                except (json.JSONDecodeError, KeyError, TypeError, AttributeError):
                    continue
        self._items = loaded

    def _persist_locked(self) -> None:
        _atomic_write_lines(
            self._url,
            [json.dumps(p.to_dict(), ensure_ascii=False) for p in self._items.values()],
        )

    def snapshot(self) -> list[YBOpenProposition]:
        with self._locked():
            self._load_locked()
            return list(self._items.values())

    def register_open_proposition(self, p: YBOpenProposition) -> None:
        with self._locked():
            self._load_locked()
            self._items[p.identifier] = p
            self._persist_locked()

    def propositions_similar_to(self, fp: YBContextFingerprint, limit: int = 3) -> list[YBOpenProposition]:
        """Recall by SCENARIO SIMILARITY only. Confidence affects ranking, never
        reachability — otherwise decay silently removes a proposition from recall
        before `max_attempts` can abandon it (defect #3: Abandoned was dead code).
        A decaying proposition must stay findable so it can be abandoned explicitly.
        """
        with self._locked():
            self._load_locked()
            hits: list[tuple[YBOpenProposition, float]] = []
            for p in self._items.values():
                if p.status in (YBPropositionStatus.CLOSED, YBPropositionStatus.ABANDONED):
                    continue
                sim = p.fingerprint.similarity_to(fp)
                if sim >= self._threshold:
                    hits.append((p, sim * p.confidence))  # confidence orders, never gates
            hits.sort(key=lambda x: x[1], reverse=True)
            return [p for p, _ in hits[:limit]]

    def abandoned_similar_to(self, fp: YBContextFingerprint, limit: int = 3) -> list[YBOpenProposition]:
        """Return terminal propositions for the same scenario.

        Abandoned is a cross-run decision: recalling it must stop before any
        action executes, otherwise every new run creates a fresh open
        proposition and repeats the work that max_attempts already rejected.
        """
        with self._locked():
            self._load_locked()
            hits: list[tuple[YBOpenProposition, float]] = []
            for p in self._items.values():
                if p.status != YBPropositionStatus.ABANDONED:
                    continue
                sim = p.fingerprint.similarity_to(fp)
                if sim >= self._threshold:
                    hits.append((p, sim * p.confidence))
            hits.sort(key=lambda x: x[1], reverse=True)
            return [p for p, _ in hits[:limit]]

    def find_or_create_open(self, fp: YBContextFingerprint) -> YBOpenProposition:
        """Merge a new failure into a similar OPEN proposition instead of spawning
        a fresh uuid each time. Keeps ONE proposition per problem: feedback and
        attempts accumulate on it, Abandoned becomes reachable, and the store
        stops growing without bound (defect #3 + fragmented feedback).
        """
        with self._locked():
            self._load_locked()
            best: YBOpenProposition | None = None
            best_sim = 0.0
            for p in self._items.values():
                if p.status not in (YBPropositionStatus.OPEN, YBPropositionStatus.CONVERGING):
                    continue
                sim = p.fingerprint.similarity_to(fp)
                if sim >= self._threshold and sim > best_sim:
                    best, best_sim = p, sim
            if best is not None:
                merged = list(dict.fromkeys(
                    best.fingerprint.attempted_actions + fp.attempted_actions
                ))
                best.fingerprint = YBContextFingerprint(
                    best.fingerprint.goal, best.fingerprint.state_snapshot, merged
                )
                best.status = YBPropositionStatus.OPEN
                self._persist_locked()
                return best
            p = YBOpenProposition(identifier=str(uuid.uuid4()), fingerprint=fp)
            self._items[p.identifier] = p
            self._persist_locked()
            return p

    def mark_recalled(self, identifier: str) -> None:
        with self._locked():
            self._load_locked()
            p = self._items.get(identifier)
            if p:
                p.last_recalled_at = datetime.now(timezone.utc).isoformat()
                self._persist_locked()

    def mark_converged(self, identifier: str, path: str) -> None:
        with self._locked():
            self._load_locked()
            p = self._items.get(identifier)
            if p:
                p.status = YBPropositionStatus.CLOSED
                p.convergence_path = path
                self._persist_locked()

    def mark_abandoned(self, identifier: str, reason: str) -> None:
        with self._locked():
            self._load_locked()
            p = self._items.get(identifier)
            if p:
                p.status = YBPropositionStatus.ABANDONED
                p.abandon_reason = reason
                self._persist_locked()

    def update(self, p: YBOpenProposition) -> None:
        with self._locked():
            self._load_locked()
            self._items[p.identifier] = p
            self._persist_locked()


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
        kind = _seed_text(seed, "kind", YBDimensionKind.ENTRY_ALIAS)
        params = _seed_params(seed)
        if "status" in seed:
            # 种子自带的 status 不能自称 verified/rejected（grow_branch 会照用，
            # 这里同样拒绝，免得同一个字段在两条路径上含义不一致）。
            _seed_status(seed)
        # A bare command string is DATA, not a behavior. The seed must carry its
        # own judgment rule; inheriting the base verify would smuggle data in as
        # a behavior and defeat the whole point of the abstraction.
        verify_expr = seed.get("verify_expr")
        if not params or not verify_expr:
            raise ValueError(
                "behavior seed needs BOTH action_params and verify_expr "
                "(a command/procedure alone is data, not a behavior)"
            )
        if not isinstance(verify_expr, str):
            raise ValueError(f"verify_expr must be a string, got {type(verify_expr).__name__}")
        branch = YBBehaviorBranch(
            name=_seed_text(seed, "name", _seed_text(seed, "source_path", f"variant-1")),
            action=YBSkillAction(
                name=_seed_text(seed, "action_name", f"internalized:{kind}"),
                kind=_seed_text(seed, "action_kind", YBActionKind.SHELL),
                params=params,
                pre_condition=YBCondition(_seed_expr(seed, "pre", "true")),
                post_condition=YBCondition(verify_expr),
                timeout=_seed_number(seed, "timeout", 3.0),
                poll_interval=_seed_number(seed, "poll_interval", 0.5),
            ),
            verify_expr=verify_expr,
            env_guard=YBCondition(_seed_expr(seed, "env_guard", "true")),
            status=status,
            source_path=_seed_text(seed, "source_path", f"seed:{kind}"),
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
        # The fallback order is the executable policy; its first action defines
        # the base goal criterion. Do not accidentally verify an action that is
        # not even reachable through the policy.
        for name in self._skill.fallback_order:
            action = self._skill.action_named(name)
            if action is not None and action.post_condition.expression and action.post_condition.expression != "true":
                return action.post_condition.expression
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

    def matches(self, state: YBSkillState, strict: bool = False) -> bool:
        """Is this branch applicable in the current environment?"""
        return self.env_guard.evaluate(state, strict=strict)

    def missing_guard_keys(self, state: YBSkillState) -> set[str]:
        """Environment keys this branch expects but the observation lacks."""
        return self.env_guard.missing_keys(state)

    def confidence(self) -> float:
        return self._CONFIDENCE.get(self.status, 0.55)


class YBSeedBehavior(YBBehavior):
    """Child behavior = a set of flow variants (branches) sharing one intent.

    Compiled from a seed by the behavior module. Synthesized ≠ correct: every
    branch starts PROVISIONAL and only reality (execution + verify) promotes it.
    Next time the same intent appears, policy() selects the matching branch by
    environment; new environments grow a new branch → self-iteration.
    """

    passed_branch: "YBBehaviorBranch | None" = None  # the one branch reality actually verified

    def __init__(self, intent: str, source_path: str, reads: set[str],
                 branches: list[YBBehaviorBranch] | None = None,
                 status: str = YBBehaviorStatus.PROVISIONAL) -> None:
        super().__init__(intent=intent, source_path=source_path)
        self._reads = reads
        self.branches: list[YBBehaviorBranch] = branches or []
        self.status = status
        self.passed_branch = None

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
        """Environment-aware fallback: only branches whose env_guard matches
        THIS state may count. Used when no specific executed branch is given.
        Never lets a home branch's criterion pass a work-environment check.
        """
        return any(YBCondition(br.verify_expr).evaluate(state)
                   for br in self.branches if br.matches(state))

    def verify_branch(self, state, branch: YBBehaviorBranch) -> bool:
        """Judge exactly the branch that was actually executed. This is the
        authoritative check used by reality verification during convergence —
        a branch passes only its OWN criterion, never a sibling's."""
        return YBCondition(branch.verify_expr).evaluate(state)

    def verify_expression(self) -> str:
        return self.branches[0].verify_expr if self.branches else "true"

    def grow_branch(self, seed: dict[str, Any], goal: str | None = None) -> YBBehaviorBranch:
        """Iterate the child behavior: add a new flow variant from a seed.
        Used when an existing intent meets a new environment, or a proven flow
        needs a refinement — the behavior grows instead of being replaced.
        """
        params = _seed_params(seed)
        verify_expr = seed.get("verify_expr") or self.verify_expression()
        if not params or not verify_expr:
            raise ValueError("branch seed needs BOTH action_params and verify_expr")
        if not isinstance(verify_expr, str):
            raise ValueError(f"verify_expr must be a string, got {type(verify_expr).__name__}")
        env_expr = _seed_expr(seed, "env_guard", "true")
        branch_no = len(self.branches) + 1
        br = YBBehaviorBranch(
            name=_seed_text(seed, "name", _seed_text(seed, "source_path", f"variant-{branch_no}")),
            action=YBSkillAction(
                name=_seed_text(seed, "action_name", f"branch:{self.intent}:{branch_no}"),
                kind=_seed_text(seed, "action_kind", YBActionKind.SHELL),
                params=params,
                pre_condition=YBCondition(_seed_expr(seed, "pre", "true")),
                post_condition=YBCondition(verify_expr),
                timeout=_seed_number(seed, "timeout", 3.0),
                poll_interval=_seed_number(seed, "poll_interval", 0.5),
            ),
            verify_expr=verify_expr,
            env_guard=YBCondition(env_expr),
            status=_seed_status(seed),
            source_path=_seed_text(seed, "source_path", f"branch:{self.intent}:{branch_no}"),
        )
        # Content dedup: re-proposing the same variant must not pile up duplicates.
        key = _branch_key(br)
        if any(_branch_key(existing) == key for existing in self.branches):
            return next(b for b in self.branches if _branch_key(b) == key)
        self.branches.append(br)
        self._reads |= _keys_in_expression(env_expr) | _keys_in_expression(verify_expr)
        return br


def _branch_key(br: "YBBehaviorBranch") -> tuple:
    """Content identity of a branch (name excluded — auto-generated, not content).

    Two behaviors sharing (intent, source_path) can still carry different
    variants, so registry merges compare branches by content — re-proposing the
    same variant must not pile up duplicates.  Name is excluded because it is
    auto-generated (variant-N) and not part of the semantic content.
    """
    return (
        json.dumps(br.action.params, sort_keys=True, ensure_ascii=False),
        br.verify_expr,
        br.env_guard.expression,
        br.action.kind,
        br.action.pre_condition.expression,
        br.action.timeout,
        br.action.poll_interval,
    )


def _branch_to_dict(br: "YBBehaviorBranch") -> dict[str, Any]:
    return {
        "name": br.name,
        "action": br.action.to_dict(),
        "verify_expr": br.verify_expr,
        "env_guard": br.env_guard.expression,
        "status": br.status,
        "source_path": br.source_path,
    }


def _branch_from_dict(d: dict[str, Any]) -> "YBBehaviorBranch":
    return YBBehaviorBranch(
        name=d["name"],
        action=YBSkillAction.from_dict(d["action"]),
        verify_expr=d["verify_expr"],
        env_guard=YBCondition(d.get("env_guard", "true")),
        status=d.get("status", YBBehaviorStatus.PROVISIONAL),
        source_path=d.get("source_path", ""),
    )


def _behavior_to_dict(b: YBBehavior) -> dict[str, Any]:
    """Serialize a registered behavior.

    Only the two behavior shapes this framework produces are persistable; a
    custom YBBehavior subclass carrying arbitrary runtime state is rejected
    loudly rather than silently dropped on the next restart.
    """
    if isinstance(b, YBSeedBehavior):
        return {
            "type": "seed",
            "intent": b.intent,
            "source_path": b.source_path,
            "reads": sorted(b.reads),
            "status": b.status,
            "branches": [_branch_to_dict(br) for br in b.branches],
        }
    if isinstance(b, YBSkillBehavior):
        return {
            "type": "skill",
            "intent": b.intent,
            "source_path": b.source_path,
            "skill": b._skill.to_dict(),
        }
    raise TypeError(
        f"behavior {type(b).__name__} cannot be persisted; "
        "only YBSeedBehavior and YBSkillBehavior are supported"
    )


def _behavior_from_dict(d: dict[str, Any]) -> YBBehavior:
    kind = d.get("type")
    if kind == "seed":
        return YBSeedBehavior(
            intent=d["intent"],
            source_path=d.get("source_path", ""),
            reads=set(d.get("reads", [])),
            branches=[_branch_from_dict(x) for x in d.get("branches", [])],
            status=d.get("status", YBBehaviorStatus.PROVISIONAL),
        )
    if kind == "skill":
        return YBSkillBehavior(YBSkill.from_dict(d["skill"]))
    raise ValueError(f"unknown behavior record type: {kind!r}")


class YBBehaviorRegistry:
    """Stores BEHAVIORS (policy + verify) with a lifecycle status, not commands.

    - provisional: co-synthesized by LLM + behavior module, not yet confirmed
    - verified:    reality executed + verify() passed, safe to reuse at high confidence
    - rejected:    failed verification, decayed, revived only on similar recall

    Pass `url` to keep internalized behaviors across restarts. Unlike the
    proposition store this registry does NOT reload before mutating: callers
    hold live behavior objects and mutate them in place (grow_branch,
    passed_branch), so replacing the in-memory list would detach them. Writes
    are atomic and lock-serialized, but two processes over the same file are
    last-writer-wins — one process owns the registry at a time.
    """

    def __init__(self, url: str | Path | None = None) -> None:
        self._behaviors: list[YBBehavior] = []
        self._url = Path(url) if url is not None else None
        self._thread_lock = threading.RLock()
        if self._url is not None:
            with _file_lock(self._url, self._thread_lock):
                self._load_locked()

    def _load_locked(self) -> None:
        loaded: list[YBBehavior] = []
        skipped = 0
        if self._url is not None and self._url.exists():
            for line in self._url.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    loaded.append(_behavior_from_dict(json.loads(line)))
                except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                    skipped += 1
                    continue
        if skipped:
            print(f"[Behavior registry] {skipped} 条记录无法解析，已跳过: {self._url}")
        self._behaviors = loaded

    def _ensure_persistable(self, behavior: YBBehavior) -> None:
        """Fail BEFORE mutating: a behavior that cannot be serialized must never
        leave memory ahead of disk."""
        if self._url is None:
            return
        json.dumps(_behavior_to_dict(behavior), ensure_ascii=False)

    def _persist(self) -> None:
        if self._url is None:
            return
        with _file_lock(self._url, self._thread_lock):
            _atomic_write_lines(
                self._url,
                [json.dumps(_behavior_to_dict(b), ensure_ascii=False) for b in self._behaviors],
            )

    def save(self) -> None:
        """Persist behaviors a caller mutated in place (e.g. grow_branch)."""
        self._persist()

    @staticmethod
    def _matches(fp: YBContextFingerprint, b: YBBehavior) -> bool:
        intent = b.intent
        if not intent:
            return False  # an empty intent would prefix-match every goal
        return fp.goal == intent or fp.goal.startswith(intent)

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

    @staticmethod
    def _merge_branches(target: YBBehavior, source: YBBehavior) -> dict[int, "YBBehaviorBranch"]:
        """Fold source's branches into target, de-duplicated by content.

        Returns a map from source branch id to the canonical branch now living
        on target, so a branch reality just verified can be promoted on the
        registered instance instead of being dropped with the source object.
        """
        if not hasattr(target, "branches"):
            return {}
        mapping: dict[int, "YBBehaviorBranch"] = {}
        for br in getattr(source, "branches", []):
            key = _branch_key(br)
            canonical = next((x for x in target.branches if _branch_key(x) == key), None)
            if canonical is None:
                target.branches.append(br)
                canonical = br
            mapping[id(br)] = canonical
        return mapping

    def register(self, behavior: YBBehavior) -> None:
        """Register a behavior AFTER reality passed — synthesis alone never verifies.

        Only the branch reality actually verified (`behavior.passed_branch`) is
        promoted. Sibling branches keep their status: a `rejected` branch stays
        rejected and can still be recalled later.

        When a behavior with the same (intent, source_path) is already
        registered, the new object's branches are folded into it first —
        otherwise the branch that just passed reality would be dropped together
        with the object carrying it.
        """
        self._ensure_persistable(behavior)
        sig = (behavior.intent, behavior.source_path)
        target: YBBehavior | None = None
        for b in self._behaviors:
            if (b.intent, b.source_path) == sig:
                target = b
                break
        if target is None:
            self._behaviors.append(behavior)
            target = behavior
            mapping: dict[int, "YBBehaviorBranch"] = {}
        else:
            mapping = self._merge_branches(target, behavior)

        # The object that just passed reality wins over whatever the registered
        # instance remembers from an earlier round.
        passed = getattr(behavior, "passed_branch", None)
        if passed is not None:
            passed = mapping.get(id(passed), passed)
        try:
            if passed is not None:
                # Promote only the verified branch; leave rejected siblings alone.
                passed.status = YBBehaviorStatus.VERIFIED
                if hasattr(target, "branches") and any(
                    br.status == YBBehaviorStatus.VERIFIED for br in target.branches
                ):
                    target.status = YBBehaviorStatus.VERIFIED
                print(f"[Behavior verified] intent={target.intent} path={target.source_path} "
                      f"branch={passed.name} (only verified branch promoted)")
            elif not getattr(target, "branches", None):
                # Legacy single-action behavior with no branch structure.
                target.status = YBBehaviorStatus.VERIFIED
                print(f"[Behavior verified] intent={target.intent} path={target.source_path} "
                      f"(legacy single action)")
            else:
                print(f"[Behavior registered] intent={target.intent} path={target.source_path} "
                      f"— no branch marked passed, nothing promoted")
        finally:
            # One-shot credential: a stale passed_branch must not promote
            # anything in a later round.
            for obj in (behavior, target):
                if hasattr(obj, "passed_branch"):
                    obj.passed_branch = None
        self._persist()

    def promote_branch(self, behavior: YBBehavior, branch: "YBBehaviorBranch") -> None:
        """Promote exactly one flow variant after it passed reality."""
        self._ensure_persistable(behavior)
        branch.status = YBBehaviorStatus.VERIFIED
        behavior.status = YBBehaviorStatus.VERIFIED
        print(f"[Branch verified] intent={behavior.intent} branch={branch.name} "
              f"env_guard={branch.env_guard.expression}")
        self._persist()

    def reject_branch(self, behavior: YBBehavior, branch: "YBBehaviorBranch") -> None:
        """Decay exactly one failed variant. The behavior stays verified if any
        other branch is verified; otherwise it decays too and waits for recall.
        """
        self._ensure_persistable(behavior)
        branch.status = YBBehaviorStatus.REJECTED
        branches = getattr(behavior, "branches", [])
        if branches and not any(br.status == YBBehaviorStatus.VERIFIED for br in branches):
            behavior.status = YBBehaviorStatus.REJECTED
        print(f"[Branch rejected] intent={behavior.intent} branch={branch.name} "
              f"(decayed, waits for recall)")
        self._persist()

    def register_provisional(self, behavior: YBBehavior) -> None:
        """Record a freshly co-synthesized hypothesis; NOT yet trusted."""
        self._ensure_persistable(behavior)
        sig = (behavior.intent, behavior.source_path)
        for b in self._behaviors:
            if (b.intent, b.source_path) == sig:
                # Keep the registered instance's status, but adopt any variant it
                # does not carry yet — otherwise the branch about to be tested
                # (and possibly rejected) would never reach the registry.
                self._merge_branches(b, behavior)
                self._persist()
                return
        self._behaviors.append(behavior)
        self._log(behavior, "provisional (awaiting reality)")
        self._persist()

    def reject(self, behavior: YBBehavior) -> None:
        self._ensure_persistable(behavior)
        sig = (behavior.intent, behavior.source_path)
        for b in self._behaviors:
            if (b.intent, b.source_path) == sig:
                # Decay only non-verified branches; verified siblings survive.
                for br in getattr(b, "branches", []):
                    if br.status != YBBehaviorStatus.VERIFIED:
                        br.status = YBBehaviorStatus.REJECTED
                if not any(br.status == YBBehaviorStatus.VERIFIED
                           for br in getattr(b, "branches", [])):
                    b.status = YBBehaviorStatus.REJECTED
                self._log(b, "rejected (decayed, waits for recall)")
                self._persist()
                return
        # Unregistered behavior: reject all branches.
        behavior.status = YBBehaviorStatus.REJECTED
        for br in getattr(behavior, "branches", []):
            br.status = YBBehaviorStatus.REJECTED
        self._behaviors.append(behavior)
        self._log(behavior, "rejected (decayed, waits for recall)")
        self._persist()

    def _log(self, b: YBBehavior, tag: str) -> None:
        action = getattr(b, "action", None)
        print(f"[Behavior {tag}] intent={b.intent} path={b.source_path} "
              f"action={action.params if action else '-'}")

    def all_with_status(self) -> list[dict[str, Any]]:
        return [{"intent": b.intent, "source": b.source_path,
                 "status": getattr(b, "status", YBBehaviorStatus.VERIFIED)}
                for b in self._behaviors]

    def behaviors(self) -> list[YBBehavior]:
        """Live behavior objects, for inspection and for callers that must
        mutate a registered behavior in place."""
        return list(self._behaviors)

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
                 execution: YBActionExecution, times: int, interval: float,
                 branch: "YBBehaviorBranch | None" = None,
                 action: YBSkillAction | None = None) -> bool:
    """Poll perception and let the BEHAVIOR judge success — no hardcoded state key.

    `branch` must be the branch whose action was actually executed. When given,
    ONLY that branch's verify_expr decides — a sibling branch passing cannot
    rescue it. For base-skill candidates there is no branch, so the executed
    action's own postcondition is authoritative; falling back to the behavior's
    first action can falsely verify a different fallback.
    """
    for _ in range(times):
        s, _err = perception.observe()
        if branch is not None and hasattr(behavior, "verify_branch"):
            passed = behavior.verify_branch(s, branch)
        elif action is not None:
            passed = action.post_condition.evaluate(s)
        else:
            passed = behavior.verify(s, execution, perception)
        if passed:
            return True
        time.sleep(interval)
    return False


class YBConvergenceStrategy(ABC):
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
        outcome_keys = _keys_in_expression(behavior.verify_expression())
        for seed in seeds:
            seed_verify = seed.get("verify_expr")
            env_expr = seed.get("env_guard") or _guard_from_state(
                state,
                exclude=outcome_keys | (
                    _keys_in_expression(seed_verify) if isinstance(seed_verify, str) else set()
                ),
            )
            target = next((b for b in verified if isinstance(b, YBSeedBehavior)), None)
            if target is not None and not any(br.matches(state) for br in target.branches):
                try:
                    seed = dict(seed)
                    seed["env_guard"] = env_expr
                    br = target.grow_branch(seed, goal=p.fingerprint.goal)
                    new_branches.append((target, br))
                    self._registry.save()
                    print(f"  [Iterate] 行为「{target.intent}」长出新分支 "
                          f"{br.name} (env_guard={env_expr})")
                    continue
                except ValueError as e:
                    print(f"  [Branch rejected] {e}")
            try:
                child = behavior.spawn(seed, goal=p.fingerprint.goal)
            except ValueError as e:
                print(f"  [Spawn rejected] {e}")
                _record_seed_rejection(p, state, seed, f"种子被行为模块拒绝: {e}")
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
                    missing = br.missing_guard_keys(cur)
                    if missing:
                        print(f"  [Guard warning] 分支 {br.name} 的环境键缺失 "
                              f"{sorted(missing)}；保守判定为不匹配")
                    if owner is b and br.matches(cur):
                        cands = [YBBehaviorCandidate(br.action, f"new-branch:{br.name}",
                                                     br.confidence(), b, br)]
            for cand in cands:
                ok, _err = execution.execute(cand.action, cur)
                # Verify the EXACT branch whose action ran. A sibling passing
                # cannot rescue this one (defect #1).
                passed = ok and _poll_verify(perception, b, execution, 4, 0.4,
                                             branch=cand.branch, action=cand.action)
                if passed:
                    # Mark the single verified branch; executor promotes only
                    # this one, so a sibling's rejected status survives (#2).
                    if isinstance(b, YBSeedBehavior) and cand.branch is not None:
                        b.passed_branch = cand.branch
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
    """Ask for a BEHAVIOR SEED the perception module could not synthesize.

    A human seed is still fallible. When a verified behavior for the same intent
    already exists but has no branch matching this environment, the seed grows
    a NEW branch on that behavior instead of registering a second behavior with
    the same intent. This keeps the "one intent, many environment branches"
    invariant true on the collaborative path too.
    """

    def __init__(self, sink: YBClarificationSink,
                 registry: "YBBehaviorRegistry | None" = None) -> None:
        self._sink = sink
        self._registry = registry

    def set_registry(self, registry: "YBBehaviorRegistry | None") -> None:
        self._registry = registry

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
            try:
                answer, kind = seed
            except (TypeError, ValueError):
                _record_seed_rejection(p, None, {"source_path": "seed"},
                                       "seed tuple is not (answer, kind)")
                return False, None, None
            seed = {
                "kind": kind,
                "action_params": {"command": answer},
                "verify_expr": behavior.verify_expression() or "true",
            }
        if not seed:
            return False, None, None
        if not isinstance(seed, dict):
            # A bare string is not a behavior seed — record the rejection.
            _record_seed_rejection(p, None, {"source_path": "seed"},
                                   f"seed must be a dict, got {type(seed).__name__}")
            return False, None, None

        state, _ = perception.observe()
        child: YBBehavior | None = None
        if self._registry is not None:
            verified = self._registry.behaviors_for_fingerprint(p.fingerprint)
            target = next((b for b in verified if isinstance(b, YBSeedBehavior)), None)
            # A rejected branch still "matches" the environment, but it is not
            # usable. The human's new seed must grow a fresh branch on the same
            # behavior rather than registering a second behavior with the same
            # intent and losing the verified siblings.
            no_usable_branch = target is not None and not any(
                br.matches(state) and br.status != YBBehaviorStatus.REJECTED
                for br in target.branches
            )
            if no_usable_branch:
                seed = dict(seed)
                if not seed.get("env_guard"):
                    seed_verify = seed.get("verify_expr")
                    seed["env_guard"] = _guard_from_state(
                        state,
                        exclude=(_keys_in_expression(behavior.verify_expression())
                                 | (_keys_in_expression(seed_verify)
                                    if isinstance(seed_verify, str) else set())),
                    )
                try:
                    grown = target.grow_branch(seed, goal=p.fingerprint.goal)
                    child = target
                    self._registry.save()
                    print(f"  [Iterate] 协作种子在同一行为上长出新分支 "
                          f"{grown.name} (env_guard={grown.env_guard.expression})")
                except ValueError as e:
                    print(f"  [Branch rejected] {e}")

        if child is None:
            try:
                child = behavior.spawn(seed, goal=p.fingerprint.goal)
            except ValueError as e:
                # A malformed seed must not blow up the round: record it as
                # feedback so the next attempt — and whoever answered — sees it.
                print(f"  [Spawn rejected] {e}")
                _record_seed_rejection(p, state, seed, f"种子被行为模块拒绝: {e}")
                return False, None, None

        cands = child.policy(state, None, p)
        if not cands and child is not None and self._registry is not None:
            # A just-grown branch may be invisible to policy() if its guard
            # diagnostics differ; verify it explicitly this round.
            latest = child.branches[-1] if isinstance(child, YBSeedBehavior) and child.branches else None
            if latest is not None and latest.matches(state):
                cands = [YBBehaviorCandidate(latest.action, f"new-branch:{latest.name}",
                                             latest.confidence(), child, latest)]
        for cand in cands:
            ok, _err = execution.execute(cand.action, state)
            if ok and _poll_verify(perception, child, execution, 4, 0.4,
                                    branch=cand.branch, action=cand.action):
                if cand.branch is not None:
                    child.passed_branch = cand.branch
                return True, f"collaborative:{child.source_path}", child
            # Human-seeded hypotheses are fallible too — reality judges them.
            obs, _ = perception.observe()
            verify_expr = (cand.branch.verify_expr if cand.branch is not None
                           else child.verify_expression())
            p.feedback.add(YBFeedbackItem(
                action_params=dict(cand.action.params),
                verify_expr=verify_expr,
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
                 synthesizer: YBBehaviorSynthesizer | None = None,
                 registry: "YBBehaviorRegistry | None" = None) -> None:
        self._auto = autonomous
        self._collab = collaborative
        self._store = store
        self._max = max_attempts
        self._synth = synthesizer
        if registry is not None:
            setter = getattr(self._collab, "set_registry", None)
            if setter is not None:
                setter(registry)

    def converge(self, p, execution, perception, behavior):
        """Return (converged, path, child_behavior, abandoned).

        Autonomous vs collaborative is decided by STAGNATION, not raw attempt
        count: a round that produced a new hypothesis (feedback grew) is real
        exploration and earns another autonomous turn, even after earlier
        failures. Only consecutive rounds with no new hypothesis → ask a human.

        `max_attempts` bounds total work and makes Abandoned reachable, but it
        must never preempt the FIRST collaborative round: a proposition that
        stagnates right at the cap would otherwise be abandoned without ever
        asking anyone, which is exactly the guarantee this path exists for.
        """
        collaboration_due = p.stagnation_count >= 2
        first_collaboration_pending = collaboration_due and p.collaboration_attempts == 0
        if p.convergence_attempts >= self._max and not first_collaboration_pending:
            self._store.mark_abandoned(p.identifier, "当前观测能力下不可解（防重复撞墙）")
            return False, None, None, True

        feedback_before = len(p.feedback.items)
        strategy = self._collab if collaboration_due else self._auto
        converged, path, child = strategy.attempt_converge(
            p, execution, perception, behavior, self._synth,
        )
        if converged:
            p.stagnation_count = 0
            # Persist before the executor closes the proposition: mark_converged
            # reloads from disk and would otherwise drop this round's feedback.
            self._store.update(p)
            return True, path, child, False

        # Did this round try any NEW hypothesis? Growing feedback means the
        # perception module is still exploring (guided by reality) — reset the
        # stagnation counter so it keeps its autonomous turn.
        if len(p.feedback.items) > feedback_before:
            p.stagnation_count = 0
        else:
            p.stagnation_count += 1
        if collaboration_due:
            p.collaboration_attempts += 1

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
        name = j.get("name", "unnamed")
        goal = j.get("goal", name)
        if not isinstance(name, str) or not name:
            problems.append("name must be a non-empty string")
        if not isinstance(goal, str):
            problems.append("goal must be a string")
        skill = YBSkill(name=name if isinstance(name, str) else "unnamed",
                        goal=goal if isinstance(goal, str) else "")
        actions = j.get("actions", [])
        if not isinstance(actions, list):
            problems.append(f"actions must be a list, got {type(actions).__name__}")
            actions = []
        for idx, ad in enumerate(actions):
            try:
                a = YBSkillAction.from_dict(ad)
            except (KeyError, TypeError, ValueError) as e:
                problems.append(f"actions[{idx}] invalid: {e}")
                continue
            skill.actions.append(a)
        # 默认从 skill 自身推断状态键，此时任何引用都已在词表内，校验必然恒真
        # （旧的死代码）；只有调用方显式声明了封闭词表，越界引用才算错误。
        if self._extra_known:
            for a in skill.actions:
                for label, expr in (("pre", a.pre_condition.expression),
                                    ("post", a.post_condition.expression)):
                    for k in _keys_in_expression(expr):
                        if k not in self._extra_known:
                            problems.append(f"{label} references unknown state key: {k}")
        fallback_order = j.get("fallback_order", [])
        if not isinstance(fallback_order, list):
            problems.append(f"fallback_order must be a list, got {type(fallback_order).__name__}")
            fallback_order = []
        for idx, n in enumerate(fallback_order):
            if not isinstance(n, str) or not n:
                problems.append(f"fallback_order[{idx}] must be a non-empty string")
            elif not skill.action_named(n):
                problems.append(f"fallback references non-existent action: {n}")
        skill.fallback_order = [n for n in fallback_order if isinstance(n, str)]
        sub_skills = j.get("sub_skills", [])
        if not isinstance(sub_skills, list):
            problems.append(f"sub_skills must be a list, got {type(sub_skills).__name__}")
            sub_skills = []
        for idx, n in enumerate(sub_skills):
            if not isinstance(n, str) or not n:
                problems.append(f"sub_skills[{idx}] must be a non-empty string")
        skill.sub_skills = [n for n in sub_skills if isinstance(n, str)]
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
        if ctx.behavior.verify_expression() and ctx.behavior.verify(
            self._current_state, self._execution, self._perception
        ):
            self._write_trace(ctx, YBRunOutcome.SUCCEEDED, None, None)
            ctx.outcome = YBRunOutcome.SUCCEEDED
            return
        self._recall_then(ctx)

    def _recall_then(self, ctx: _RunCtx) -> None:
        fp = YBContextFingerprint(ctx.skill.goal, self._current_state.snapshot(), list(ctx.tried))
        abandoned = self._store.abandoned_similar_to(fp, limit=1)
        if abandoned:
            p = abandoned[0]
            self._write_trace(ctx, YBRunOutcome.ABANDONED, None, p.identifier)
            ctx.outcome, ctx.proposition_id = YBRunOutcome.ABANDONED, p.identifier
            return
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
        # Save parent's state so sub-skill observe doesn't clobber it.
        saved_state = self._current_state
        try:
            outcome, failure, proposition_id = self.run_skill(sub)
        finally:
            self._current_state = saved_state
        if outcome not in (YBRunOutcome.SUCCEEDED, YBRunOutcome.CONVERGED):
            ctx.outcome = outcome or YBRunOutcome.SUSPENDED
            ctx.failure = failure
            ctx.proposition_id = proposition_id
            return
        self._sub_skill_at(i + 1, ctx)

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
        # Merge into a similar OPEN proposition rather than minting a new uuid
        # every run — so feedback/attempts persist and the store stays bounded.
        p = self._store.find_or_create_open(fp)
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
