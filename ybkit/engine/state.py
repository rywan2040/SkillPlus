from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any

from .types import YBConditionError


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
        # Do not use ``expression or "true"`` before validating the type:
        # JSON ``false`` would otherwise be silently converted to the
        # always-true default.  Conditions are expression strings; callers must
        # spell a constant as the string ``"false"``/``"true"``.
        if not isinstance(expression, str):
            raise TypeError(
                "condition must be a string, "
                f"got {type(expression).__name__}"
            )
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
