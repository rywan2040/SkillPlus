import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from yb_mcp import server
from ybkit.engine import perception
from ybkit.workspace import Workspace


@pytest.mark.parametrize("body", ['{', '[]', '{"bad": {}}', '{"bad":{"skill_json":"{}","seeds":[null]}}', None])
def test_failed_load_preserves_both_workspaces(tmp_path, monkeypatch, body):
    monkeypatch.setattr(server, "_CTX", {})
    monkeypatch.setattr(server, "_RUNS", {})
    adapter = str(Path(server.__file__).with_name("adapter_demo.py"))
    server._init(adapter, str(tmp_path / "first"))
    server._RUNS["first"] = {"skill_json": "{}"}
    ctx = server._CTX.copy()
    other = Workspace.open(tmp_path / "second")
    original = body if body is not None else '{"old":{"skill_json":"{}"}}'
    other.runs.write_text(original, encoding="utf-8")
    with monkeypatch.context() as patch:
        if body is None:
            read = Path.read_text

            def fail_once(path, *args, **kwargs):
                if path == other.runs:
                    raise OSError("temporary")
                return read(path, *args, **kwargs)

            patch.setattr(Path, "read_text", fail_once)
        with pytest.raises(OSError if body is None else ValueError):
            server._init(adapter, str(other.root))
    assert server._CTX == ctx
    assert list(server._RUNS) == ["first"]
    server._save_runs()
    assert other.runs.read_text(encoding="utf-8") == original
    if body is None:
        server._init(adapter, str(other.root))
        assert server._RUNS["old"]["seeds"] == []


@pytest.mark.parametrize("platform,output", [("nt", b"chrome"), ("posix", "chrome")])
def test_process_error_rejects_partial_output(monkeypatch, platform, output):
    monkeypatch.setattr(perception, "os", SimpleNamespace(name=platform))
    result = subprocess.CompletedProcess(["probe"], 1, output, "failed")
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: result)
    state, error = perception.YBProcessPerception().observe()
    assert isinstance(error, subprocess.CalledProcessError)
    assert error.returncode == 1
    assert not state.snapshot()["browser_running"]
