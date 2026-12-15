"""MCP sibling sub-skill loading and NDJSON trace regressions."""

from __future__ import annotations

import json
from pathlib import Path

from yb_mcp import server as M


REPO = Path(__file__).resolve().parents[2]
DEMO_ADAPTER = REPO / "yb_mcp" / "adapter_demo.py"


def _init(workspace: Path) -> None:
    M._RUNS.clear()
    M._init(str(DEMO_ADAPTER), str(workspace))


def test_mcp_run_executes_declared_sibling_sub_skill(tmp_path: Path):
    workspace = tmp_path / "workspace"
    sub_skills = workspace / "sub_skills"
    sub_skills.mkdir(parents=True)
    (sub_skills / "child.json").write_text(json.dumps({
        "name": "child_skill",
        "goal": "launch the app",
        "actions": [{
            "name": "launch",
            "kind": "shell",
            "params": {"command": "launch app --profile=office"},
            "pre": "true",
            "post": "app_running == true",
        }],
        "fallback_order": ["launch"],
        "sub_skills": [],
    }), encoding="utf-8")
    _init(workspace)
    parent_json = json.dumps({
        "name": "parent_skill",
        "goal": "finish parent workflow",
        "actions": [],
        "fallback_order": [],
        "sub_skills": ["child"],
    })

    result = M._do_run(parent_json, "parent-run")
    state, error = M._CTX["perception"].observe()

    # Parent has no action after the child; its suspension is expected. The
    # observed world state proves that the declared child really ran.
    assert result["status"] == "done"
    assert error is None
    assert state.get("app_running") is True


def test_mcp_run_reports_missing_sub_skill_instead_of_skipping(tmp_path: Path):
    workspace = tmp_path / "workspace"
    _init(workspace)
    skill_json = json.dumps({
        "name": "parent_skill",
        "goal": "parent workflow",
        "actions": [],
        "fallback_order": [],
        "sub_skills": ["missing"],
    })

    result = M._do_run(skill_json, "missing-run")

    assert result["status"] == "error"
    assert "missing" in result["error"]
    assert "sub_skills" in result["error"]


def test_mcp_inspect_preserves_unicode_line_separator_and_full_trace_tail(tmp_path: Path):
    workspace = tmp_path / "workspace"
    _init(workspace)
    rows = [
        {"seq": seq, "message": "before\u2028after"}
        for seq in range(M.TRACE_TAIL + 1)
    ]
    M._CTX["trace_path"].write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )

    inspected = M._do_inspect("")

    assert len(inspected["recent_trace"]) == M.TRACE_TAIL
    assert [row["seq"] for row in inspected["recent_trace"]] == list(
        range(1, M.TRACE_TAIL + 1)
    )
    assert all(row["message"] == "before\u2028after" for row in inspected["recent_trace"])


def test_mcp_sub_skill_provider_rejects_path_traversal(tmp_path: Path):
    provider = M._build_sub_skill_provider(tmp_path / "sub_skills")

    try:
        provider("../secret")
    except ValueError as error:
        assert "simple filename" in str(error)
    else:
        raise AssertionError("path traversal must be rejected")
