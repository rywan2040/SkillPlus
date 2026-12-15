from __future__ import annotations

import inspect
from abc import ABC, abstractmethod
from typing import Any

from .state import YBSkillState
from .feedback import YBSynthesisFeedback
from .propositions import YBOpenProposition
from .behavior import YBBehavior


class YBBehaviorSynthesizer(ABC):
    """Implemented by the AI model (LLM agent).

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
        An AI model that USES it stops repeating rejected hypotheses —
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
