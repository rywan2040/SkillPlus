"""Regression tests for audit fixes (2026-12-12)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from converter.skillplus_convert import extract_json_object, _substitute
from skillmd_compiler import SkillMdGuidanceCompiler


def test_json_object_skips_single_quoted_fragment():
    text = "Example: '{\"x\": 1}' then real answer: {\"skill\": {\"name\": \"real\"}}"
    result = extract_json_object(text)
    assert result["skill"]["name"] == "real"


def test_substitute_requires_token_boundaries():
    result = _substitute("the example and a test", {"a": "X"})
    assert result == "the example and X test"
    assert "exBmple" not in result


def test_substitute_does_not_chain():
    # Replacement values must not be re-scanned: a→X then X→Y must not chain.
    result = _substitute("a a", {"a": "X", "X": "Y"})
    assert result == "X X"


def test_skillmd_compiler_rejects_invalid_json_string():
    compiler = SkillMdGuidanceCompiler(drafter=lambda md, keys: "not json at all")
    with pytest.raises(ValueError, match="invalid JSON"):
        compiler.compile("# Skill", None)


def test_skillmd_compiler_accepts_valid_json_string():
    compiler = SkillMdGuidanceCompiler(drafter=lambda md, keys: '{"name": "ok"}')
    result = compiler.compile("# Skill", None)
    assert json.loads(result)["name"] == "ok"
