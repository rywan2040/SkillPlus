from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

from .types import YBBehaviorStatus, YBRunOutcome, YBSkillErrorType
from .state import YBSkillState
from .skills import YBSkill, YBSkillFailure
from .ports import YBActionExecution, YBPerception
from .propositions import YBContextFingerprint, YBOpenProposition
from .interfaces import BehaviorRegistry, Convergence, PropositionStore, TraceSink
from .behavior import YBBehaviorCandidate, YBBehavior, YBSeedBehavior, YBSkillBehavior


# ---------------------------------------------------------------------------
# Skill executor — orchestration skeleton; behavior drives policy + verify
# ---------------------------------------------------------------------------

class YBSkillExecutor:
    def __init__(self, perception: YBPerception, execution: YBActionExecution,
                 store: PropositionStore, registry: BehaviorRegistry,
                 convergence: Convergence | None, trace: TraceSink) -> None:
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
        s, error = self._perception.observe()
        if error is not None or s is None:
            self._current_state = YBSkillState()
            self._observation_failed(ctx, error)
            return
        self._current_state = s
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
        if self._convergence is None or i >= len(lst):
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
        if i >= len(subs):
            self._dimension_then(ctx)
            return
        if self._sub_skill_provider is None:
            raise ValueError(f"missing sub-skill provider for {subs[i]!r}")
        sub = self._sub_skill_provider(subs[i])
        if sub is None:
            raise ValueError(f"unknown sub-skill: {subs[i]!r}")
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

    def _dimension_then(self, ctx: _RunCtx) -> None:
        candidates = self._candidates(ctx)
        if not candidates:
            self._suspend(ctx, YBSkillErrorType.ALL_FALLBACKS_EXHAUSTED)
            return
        timed_out: set[str] = set()
        for cand in candidates:
            a = cand.action
            if not a.pre_condition.evaluate(self._current_state):
                ctx.retries += 1
                continue
            ctx.tried.append(f"{cand.reason}:{a.name}")
            if a.name in timed_out:
                self._write_trace(ctx, YBRunOutcome.SUSPENDED, None, None,
                                  error_type=YBSkillErrorType.RETRY_AFTER_TIMEOUT,
                                  error_msg=f"action '{a.name}' retried after timeout")
                timed_out.remove(a.name)
            ok, err = self._execution.execute(a, self._current_state)
            if not ok:
                if isinstance(err, TimeoutError):
                    timed_out.add(a.name)
                ctx.retries += 1
                continue
            passed, error = self._wait_post(cand)
            if error is not None:
                self._observation_failed(ctx, error)
                return
            if not passed:
                ctx.retries += 1
                continue
            if (isinstance(cand.behavior, YBSeedBehavior) and cand.branch is not None
                    and cand.branch.status != YBBehaviorStatus.VERIFIED):
                cand.behavior.passed_branch = cand.branch
                self._registry.register(cand.behavior)
            self._write_trace(ctx, YBRunOutcome.SUCCEEDED, a.name, None)
            ctx.outcome = YBRunOutcome.SUCCEEDED
            print(f"  [Policy] chose '{a.name}' via {cand.reason} (confidence={cand.confidence})")
            return
        self._suspend(ctx, YBSkillErrorType.ALL_FALLBACKS_EXHAUSTED)

    def _observation_failed(self, ctx: _RunCtx, error: Exception | None) -> None:
        # No valid snapshot to learn from. Never replay a possibly completed action.
        ctx.outcome = YBRunOutcome.SUSPENDED
        ctx.failure = YBSkillFailure(ctx.tried[-1] if ctx.tried else "-",
                                     YBSkillErrorType.OBSERVATION_FAILED, {},
                                     datetime.now(timezone.utc).isoformat())
        self._write_trace(ctx, ctx.outcome, None, None, ctx.failure.type,
                          str(error) if error is not None else "missing observation")

    def _wait_post(self, cand: YBBehaviorCandidate) -> tuple[bool, Exception | None]:
        a = cand.action
        deadline = time.time() + a.timeout
        while True:
            s, error = self._perception.observe()
            if error is not None or s is None:
                return False, error if error is not None else ValueError("missing observation")
            self._current_state = s
            if isinstance(cand.behavior, YBSeedBehavior) and cand.branch is not None:
                passed = cand.behavior.verify_branch(s, cand.branch)
            else:
                passed = a.post_condition.evaluate(s)
            if passed:
                return True, None
            if time.time() >= deadline:
                return False, None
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
                    success: str | None, pid: str | None,
                    error_type: str | None = None,
                    error_msg: str | None = None) -> None:
        self._trace.append(
            skill=ctx.skill.name, actions_tried=list(ctx.tried),
            success_at_action=success, retries=ctx.retries,
            duration=time.time() - ctx.start_time, outcome=outcome,
            proposition_id=pid, low_conf_probe=ctx.low_confidence_probe,
            error_type=error_type, error_msg=error_msg,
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
