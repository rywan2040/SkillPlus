from __future__ import annotations

import json
import re
import time
from abc import ABC, abstractmethod

from .types import YBBehaviorStatus, YBDimensionKind, YBPropositionStatus
from .state import _guard_from_state, _keys_in_expression
from .feedback import YBFailureKind, YBFeedbackItem, _record_seed_rejection
from .skills import YBSkillAction
from .ports import YBActionExecution, YBClarificationSink, YBPerception
from .synthesis import YBBehaviorSynthesizer, _invoke_synthesize
from .propositions import YBOpenProposition
from .interfaces import BehaviorRegistry, PropositionStore
from .behavior import (
    YBBehaviorCandidate, YBBehavior, YBBehaviorBranch, YBSeedBehavior,
    _branch_key,
)


def _candidate_key(candidate: YBBehaviorCandidate) -> tuple:
    """Return semantic identity for one candidate action/branch.

    Branch content is the registry's merge key.  Base-skill candidates have no
    branch, so their serialized action is used instead.  This prevents one
    merged branch from being executed again through the source hypothesis.
    """
    if candidate.branch is not None:
        return ("branch", _branch_key(candidate.branch))
    try:
        action = candidate.action.to_dict()
    except AttributeError:
        action = repr(candidate.action)
    return ("action", json.dumps(action, sort_keys=True, ensure_ascii=False, default=repr))


# ---------------------------------------------------------------------------
# Convergence strategies — domain-free, delegated to behaviors
# ---------------------------------------------------------------------------

def _poll_verify(perception: YBPerception, behavior: YBBehavior,
                 execution: YBActionExecution, times: int, interval: float,
                 branch: "YBBehaviorBranch | None" = None,
                 action: YBSkillAction | None = None) -> bool:
    """Poll the AI model and let the BEHAVIOR judge success — no hardcoded state key.

    `branch` must be the branch whose action was actually executed. When given,
    ONLY that branch's verify_expr decides — a sibling branch passing cannot
    rescue it. For base-skill candidates there is no branch, so the executed
    action's own postcondition is authoritative; falling back to the behavior's
    first action can falsely verify a different fallback.
    """
    for _ in range(times):
        s, err = perception.observe()
        # A failed AI-model observation is not evidence of success.  In
        # particular, never promote a branch from a stale/partial state.
        if err is not None or s is None:
            return False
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
    """The AI model tries to synthesize a child behavior on its own.
    Already-internalized behaviors take priority: that is what 'growth' means —
    the next similar scenario is handled by the child behavior, not by asking again.
    """

    def __init__(self, synthesizer: YBBehaviorSynthesizer | None = None,
                 registry: BehaviorRegistry | None = None) -> None:
        self._synthesizer = synthesizer
        self._registry = registry

    def attempt_converge(self, p, execution, perception, behavior, synthesizer=None):
        syn = synthesizer or self._synthesizer
        state, state_error = perception.observe()
        if state_error is not None or state is None:
            return False, None, None
        hypotheses: list[YBBehavior] = []
        new_branches: list[tuple[YBBehavior, YBBehaviorBranch]] = []

        # Step 0 — RECALL: pull previously rejected/provisional behaviors back.
        # A hypothesis that failed once is not dead; a similar scenario re-tests it.
        recalled: list[YBBehavior] = []
        if self._registry is not None:
            recalled = self._registry.provisional_for_fingerprint(p.fingerprint)
            if recalled:
                print(f"  [Recall] 召回 {len(recalled)} 个未确认子行为重新验证")

        # Step 1 — COOPERATION with FEEDBACK: the AI model receives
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
            if not isinstance(seed, dict):
                # Isolate one malformed AI-model item; valid siblings must
                # still be compiled and reality-checked in this round.
                _record_seed_rejection(
                    p, state, {"source_path": "synthesis"},
                    f"seed must be a dict, got {type(seed).__name__}",
                )
                continue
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
        seen_candidates: set[tuple] = set()
        for b in ranked:
            if id(b) in seen:
                continue
            seen.add(id(b))
            cur, current_error = perception.observe()
            if current_error is not None or cur is None:
                continue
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
                candidate_key = _candidate_key(cand)
                if candidate_key in seen_candidates:
                    # Registering two same-intent hypotheses can merge one
                    # branch into the other.  Do not execute that canonical
                    # branch a second time through the source object.
                    continue
                seen_candidates.add(candidate_key)
                # Convergence executes candidates directly (outside the normal
                # skill executor chain), so it must enforce the same precondition
                # gate itself.  A false precondition is a hard veto: never call
                # the adapter and never let a postcondition make it look run.
                if not cand.action.pre_condition.evaluate(cur):
                    continue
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
                obs, observation_error = perception.observe()
                failure_kind = (YBFailureKind.EXECUTION_FAILED if not ok
                                else YBFailureKind.VERIFY_UNSATISFIED)
                p.feedback.add(YBFeedbackItem(
                    action_params=dict(cand.action.params),
                    verify_expr=verify_expr,
                    failure_kind=failure_kind,
                    source_path=b.source_path,
                    observation=(obs.snapshot() if observation_error is None and obs is not None else {}),
                    note=cand.reason,
                ))
                if self._registry is not None:
                    if cand.branch is not None:
                        self._registry.reject_branch(b, cand.branch)
                    elif b in hypotheses:
                        self._registry.reject(b)
        return False, None, None


class YBCollaborativeConvergence(YBConvergenceStrategy):
    """Ask for a BEHAVIOR SEED the AI model could not synthesize.

    A human seed is still fallible. When a verified behavior for the same intent
    already exists but has no branch matching this environment, the seed grows
    a NEW branch on that behavior instead of registering a second behavior with
    the same intent. This keeps the "one intent, many environment branches"
    invariant true on the collaborative path too.
    """

    def __init__(self, sink: YBClarificationSink,
                 registry: BehaviorRegistry | None = None) -> None:
        self._sink = sink
        self._registry = registry

    def set_registry(self, registry: BehaviorRegistry | None) -> None:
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

        state, state_error = perception.observe()
        if state_error is not None or state is None:
            return False, None, None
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
            # This path also bypasses YBSkillExecutor._chain_at; apply the
            # action's precondition before touching the execution adapter.
            if not cand.action.pre_condition.evaluate(state):
                continue
            ok, _err = execution.execute(cand.action, state)
            if ok and _poll_verify(perception, child, execution, 4, 0.4,
                                    branch=cand.branch, action=cand.action):
                if cand.branch is not None:
                    child.passed_branch = cand.branch
                return True, f"collaborative:{child.source_path}", child
            # Human-seeded hypotheses are fallible too — reality judges them.
            obs, observation_error = perception.observe()
            verify_expr = (cand.branch.verify_expr if cand.branch is not None
                           else child.verify_expression())
            p.feedback.add(YBFeedbackItem(
                action_params=dict(cand.action.params),
                verify_expr=verify_expr,
                failure_kind=(YBFailureKind.EXECUTION_FAILED if not ok
                              else YBFailureKind.VERIFY_UNSATISFIED),
                source_path=child.source_path,
                observation=(obs.snapshot() if observation_error is None and obs is not None else {}),
                note=cand.reason,
            ))
        return False, None, None


class YBConvergenceScheduler:
    def __init__(self, autonomous: YBConvergenceStrategy,
                 collaborative: YBConvergenceStrategy,
                 store: PropositionStore,
                 max_attempts: int = 3,
                 synthesizer: YBBehaviorSynthesizer | None = None,
                 registry: BehaviorRegistry | None = None) -> None:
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
        # AI model is still exploring (guided by reality) — reset the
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
