"""Regression tests ensuring runnable demos isolate their persisted state."""

from __future__ import annotations

import importlib
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("module_name", "demo_name"),
    [
        ("demos.main", "main"),
        ("demos.main_http", "http"),
        ("demos.main_windows", "windows"),
    ],
)
def test_main_demos_preserve_mcp_workspace_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module_name: str, demo_name: str,
) -> None:
    """A demo's reset must stay under its own namespaced workspace directory."""
    module = importlib.import_module(module_name)
    mcp_workspace = tmp_path / "workspace"
    mcp_workspace.mkdir()
    protected = {
        name: f"MCP sentinel: {name}\n"
        for name in ("propositions.ndjson", "behaviors.ndjson", "trace.ndjson", "runs.json")
    }
    for name, contents in protected.items():
        (mcp_workspace / name).write_text(contents, encoding="utf-8")

    monkeypatch.setattr(
        module.YBSkillExecutor, "run_skill",
        lambda self, skill: ("Succeeded", None, None),
    )
    monkeypatch.setattr(module.time, "sleep", lambda _seconds: None)
    if demo_name == "windows":
        monkeypatch.setattr(
            module.subprocess, "run",
            lambda args, **kwargs: subprocess.CompletedProcess(
                args, 0, stdout=b"", stderr=b""
            ),
        )

    module.main(mcp_workspace)

    for name, contents in protected.items():
        assert (mcp_workspace / name).read_text(encoding="utf-8") == contents
    isolated = mcp_workspace / "demos" / demo_name
    assert isolated.is_dir()
    assert (isolated / "propositions.ndjson.lock").exists()


@pytest.mark.parametrize(
    "script",
    ["demos/main.py", "demos/main_http.py", "demos/main_windows.py"],
)
def test_demo_cli_exposes_workspace_override(script: str) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, str(repo_root / script), "--help"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert "--workspace" in result.stdout


def test_main_branching_demo_uses_its_own_subworkspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from demos import main

    mcp_workspace = tmp_path / "workspace"
    mcp_workspace.mkdir()
    protected = mcp_workspace / "branch_prop.ndjson"
    protected.write_text("MCP branch data\n", encoding="utf-8")
    monkeypatch.setattr(
        main.YBSkillExecutor, "run_skill",
        lambda self, skill: ("Succeeded", None, None),
    )

    main.demo_branching(mcp_workspace)

    assert protected.read_text(encoding="utf-8") == "MCP branch data\n"
    isolated = mcp_workspace / "demos" / "main" / "branching"
    assert (isolated / "branch_prop.ndjson.lock").exists()
