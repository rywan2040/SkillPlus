from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from .state import YBSkillState
from .skills import YBSkillAction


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
        """Ask for a BEHAVIOR SEED the AI model cannot synthesize itself."""
