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
  AI model (LLM agent) observes and executes.
  Behavior module (YBBehavior) owns "what to do" (policy) and "how to judge"
  (verify), and owns the meta-rule (spawn) that grows child behaviors.
  A YBSkill JSON is DATA consumed by a behavior — it is not the behavior itself.

Hardening invariants:
  - malformed conditions fail at compile time; missing keys are diagnosable
  - environment guards never hardcode domain keys
  - proposition writes are locked, reloaded, and atomically committed
"""

from .engine.types import (
    YBActionKind, YBRunOutcome, YBPropositionStatus, YBBehaviorStatus, YBDimensionKind,
    YBSkillErrorType, YBConditionError, configure_utf8_output,
)
from .engine.state import (
    _KEY_RE, _STRING_LIT_RE, _quote, _keys_in_expression, _guard_from_state, YBPoint,
    YBSkillState, _split_logic, _decode_string_literal, YBCondition,
)
from .engine.seeds import (
    _seed_params, _seed_expr, _positive_number, _seed_number, _seed_text, _SEED_STATUSES,
    _seed_status,
)
from .engine.feedback import (
    _record_seed_rejection, YBFailureKind, YBFeedbackItem, YBSynthesisFeedback,
)
from .engine.skills import (
    YBSkillAction, YBSkill, YBSkillFailure, YBSkillLoader,
    YBGuidanceCompiler, bootstrap_skill,
)
from .engine.ports import YBPerception, YBActionExecution, YBClarificationSink
from .engine.synthesis import YBBehaviorSynthesizer, _invoke_synthesize
from .engine.perception import YBScreenshotPerception, YBProcessPerception, YBCompositePerception
from .engine.actions import YBMouseActionExecution, YBShellActionExecution
from .engine.propositions import YBContextFingerprint, YBOpenProposition
from .engine.storage import _file_lock, _atomic_write_lines, YBTraceLog
from .engine.store import YBFilePropositionStore
from .engine.behavior import (
    YBDimensionHint, YBBehaviorCandidate, YBBehavior, YBSkillBehavior, YBBehaviorBranch, YBSeedBehavior,
    _branch_key,
)
from .engine.registry import (
    _branch_to_dict, _branch_from_dict, _behavior_to_dict, _behavior_from_dict,
    YBBehaviorRegistry, YBDimensionRegistry,
)
from .engine.convergence import (
    _poll_verify, YBConvergenceStrategy, YBAutonomousConvergence,
    YBCollaborativeConvergence, YBConvergenceScheduler,
)
from .engine.executor import YBSkillExecutor, _RunCtx

__all__ = [
    'YBActionKind', 'YBRunOutcome', 'YBPropositionStatus', 'YBBehaviorStatus',
    'YBDimensionKind', 'YBSkillErrorType', 'YBConditionError', 'configure_utf8_output',
    'YBPoint', 'YBSkillState', 'YBCondition', 'YBFailureKind', 'YBFeedbackItem',
    'YBSynthesisFeedback', 'YBSkillAction', 'YBSkill', 'YBSkillFailure',
    'YBBehaviorCandidate', 'YBSkillLoader', 'YBGuidanceCompiler', 'bootstrap_skill',
    'YBPerception', 'YBActionExecution', 'YBClarificationSink', 'YBBehaviorSynthesizer',
    'YBScreenshotPerception', 'YBProcessPerception', 'YBCompositePerception',
    'YBMouseActionExecution', 'YBShellActionExecution', 'YBContextFingerprint',
    'YBOpenProposition', 'YBTraceLog', 'YBFilePropositionStore', 'YBDimensionHint',
    'YBBehavior', 'YBSkillBehavior', 'YBBehaviorBranch', 'YBSeedBehavior',
    'YBBehaviorRegistry', 'YBDimensionRegistry', 'YBConvergenceStrategy',
    'YBAutonomousConvergence', 'YBCollaborativeConvergence', 'YBConvergenceScheduler',
    'YBSkillExecutor',
]
