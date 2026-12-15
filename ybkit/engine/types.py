from __future__ import annotations

import sys
import time


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------

class YBActionKind:
    MOUSE = "mouse"
    SHELL = "shell"
    SCRIPT = "script"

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
    OBSERVATION_FAILED = "ObservationFailed"
    ALL_FALLBACKS_EXHAUSTED = "AllFallbacksExhausted"
    PRECONDITION_FAILED = "PreconditionFailed"
    EXECUTION_FAILED = "ExecutionFailed"
    POSTCONDITION_TIMEOUT = "PostconditionTimeout"
    NO_TIMEOUT_EXEC = "NoTimeoutExec"
    RETRY_AFTER_TIMEOUT = "RetryAfterTimeout"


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
