"""Regression coverage for Unicode-safe persistence and empty-state recall."""

from __future__ import annotations

from pathlib import Path

from ybkit import (
    YBBehaviorRegistry,
    YBContextFingerprint,
    YBFilePropositionStore,
    YBOpenProposition,
    YBSkill,
    YBSkillBehavior,
)


def test_proposition_ndjson_preserves_unicode_line_separator(tmp_path: Path) -> None:
    path = tmp_path / "propositions.ndjson"
    goal = "goal before\u2028goal after"
    store = YBFilePropositionStore(path)
    store.register_open_proposition(
        YBOpenProposition("unicode-proposition", YBContextFingerprint(goal, {}))
    )

    reloaded = YBFilePropositionStore(path)

    assert len(reloaded.snapshot()) == 1
    assert reloaded.snapshot()[0].fingerprint.goal == goal


def test_behavior_registry_ndjson_preserves_unicode_line_separator(tmp_path: Path) -> None:
    path = tmp_path / "behaviors.ndjson"
    goal = "goal before\u2028goal after"
    registry = YBBehaviorRegistry(path)
    registry.register(YBSkillBehavior(YBSkill(name="unicode", goal=goal)))

    reloaded = YBBehaviorRegistry(path)

    assert len(reloaded.behaviors()) == 1
    assert reloaded.behaviors()[0].intent == goal


def test_empty_state_goal_fingerprint_recalls_failed_proposition(tmp_path: Path) -> None:
    store = YBFilePropositionStore(tmp_path / "propositions.ndjson")
    failed = YBContextFingerprint("same goal", {}, ["skill:fallback:open"])
    proposition = YBOpenProposition("empty-state", failed)
    store.register_open_proposition(proposition)

    initial_attempt = YBContextFingerprint("same goal", {}, [])

    recalled = store.propositions_similar_to(initial_attempt, limit=1)

    assert recalled and recalled[0].identifier == proposition.identifier

