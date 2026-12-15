from __future__ import annotations

import math
from typing import Any

from .types import YBBehaviorStatus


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
