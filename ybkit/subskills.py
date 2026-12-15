"""File-backed sub-skills shared by bundle and MCP execution."""

from collections.abc import Callable
from pathlib import Path

from .core import YBSkill, YBSkillLoader


def _sub_skill_path(directory: Path, name: str) -> Path:
    """Resolve a sub-skill name under ``sub_skills`` without path traversal."""
    if not isinstance(name, str) or not name or name in {".", ".."}:
        raise ValueError(f"invalid sub-skill name: {name!r}")
    if "/" in name or "\\" in name:
        raise ValueError(f"sub-skill name must be a simple filename: {name!r}")
    base = directory.resolve()
    candidate = (base / f"{name}.json").resolve()
    try:
        candidate.relative_to(base)
    except ValueError as exc:
        raise ValueError(f"sub-skill path escapes sub_skills directory: {name!r}") from exc
    return candidate


def build_sub_skill_provider(
    directory: Path, validate: Callable[[YBSkill], None] | None = None,
) -> Callable[[str], YBSkill]:
    """Build a provider for sibling ``sub_skills/<name>.json`` files.

    All referenced descendants are loaded eagerly when the caller resolves a
    top-level child.  This makes malformed or missing files explicit errors,
    rather than allowing ``YBSkillExecutor`` to silently skip a ``None`` child.
    """
    cache: dict[str, YBSkill] = {}

    def load(name: str, stack: tuple[str, ...] = ()) -> YBSkill:
        if name in cache:
            return cache[name]
        if name in stack:
            cycle = " -> ".join((*stack, name))
            raise ValueError(f"sub-skill cycle detected: {cycle}")
        path = _sub_skill_path(directory, name)
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise ValueError(f"cannot load sub-skill {name!r} from {path}: {exc}") from exc
        skill, error = YBSkillLoader().load_from_json(text)
        if skill is None:
            raise ValueError(f"sub-skill {name!r} is invalid: {error}")
        if validate is not None:
            validate(skill)
        for child_name in skill.sub_skills:
            load(child_name, (*stack, name))
        cache[name] = skill
        return skill

    return load
