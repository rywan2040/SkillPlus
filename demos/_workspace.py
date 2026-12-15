"""Workspace path helpers shared by the runnable demos.

Each demo gets a private subdirectory below the workspace root so a demo can
reset its own state without touching the MCP server's default workspace files.
"""

from pathlib import Path


def workspace_root(path: str | Path | None = None) -> Path:
    """Return an explicit workspace root or the repository's usual default."""
    if path is not None:
        return Path(path)
    return Path("workspace")


def demo_workspace(name: str, path: str | Path | None = None) -> Path:
    """Create and return ``<workspace-root>/demos/<name>``."""
    base = workspace_root(path) / "demos" / name
    base.mkdir(parents=True, exist_ok=True)
    return base
