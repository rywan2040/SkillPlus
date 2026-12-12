"""Bridge market/Agent Skills (SKILL.md) into SkillPlus YBSkill drafts.

A SKILL.md is procedural knowledge for an LLM, not an executable behavior.
This module does not pretend to parse arbitrary prose deterministically. It
defines the boundary where an Agent/LLM reads the markdown and supplies a
drafting function; the resulting JSON is still validated by YBSkillLoader.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable

from ybkit import YBGuidanceCompiler


SkillDrafter = Callable[[str, set[str] | None], str | dict]


def read_skill_md(path: str | Path) -> str:
    """Read a market/Agent Skill as compiler input."""
    return Path(path).read_text(encoding="utf-8")


class SkillMdGuidanceCompiler(YBGuidanceCompiler):
    """Agent-backed compiler for SKILL.md content.

    `drafter` is the LLM/Agent side: it receives the full markdown plus any
    known state keys and returns a YBSkill-shaped dict or JSON string. Keeping
    this explicit avoids pretending that regex parsing can understand an
    arbitrary skill.
    """

    def __init__(self, drafter: SkillDrafter) -> None:
        self._drafter = drafter

    def compile(self, guidance: str, known_state_keys: set[str] | None = None) -> str:
        draft = self._drafter(guidance, known_state_keys)
        if isinstance(draft, dict):
            return json.dumps(draft, ensure_ascii=False)
        if isinstance(draft, str):
            try:
                json.loads(draft)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"skill drafter returned invalid JSON: {exc}"
                ) from exc
            return draft
        raise TypeError("skill drafter must return a dict or JSON string")
