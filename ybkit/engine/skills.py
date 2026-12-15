from __future__ import annotations

import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from .types import YBActionKind
from .state import YBCondition, _keys_in_expression
from .seeds import _positive_number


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

    def __post_init__(self) -> None:
        # Keep programmatic actions subject to the same validation as JSON
        # actions.  A raw JSON boolean (or any other value) is not a condition;
        # callers must provide a YBCondition built from a string expression.
        if not isinstance(self.pre_condition, YBCondition):
            raise TypeError(
                "pre_condition must be a YBCondition, "
                f"got {type(self.pre_condition).__name__}"
            )
        if not isinstance(self.post_condition, YBCondition):
            raise TypeError(
                "post_condition must be a YBCondition, "
                f"got {type(self.post_condition).__name__}"
            )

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
        pre = d.get("pre", "true")
        post = d.get("post", "true")
        for label, expression in (("pre", pre), ("post", post)):
            if not isinstance(expression, str):
                raise TypeError(
                    f"{label} must be a string expression, "
                    f"got {type(expression).__name__}"
                )
        return cls(
            name=name,
            kind=kind,
            params=params,
            pre_condition=YBCondition(pre),
            post_condition=YBCondition(post),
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
    YBSkill-shaped JSON config. Implemented by the AI model (LLM):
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
