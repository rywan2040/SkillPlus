"""Generic SKILL.md -> SkillPlus bundle converter.

The converter uses an Agent/LLM boundary to draft YBSkill data. It never
pretends that arbitrary Markdown can be deterministically parsed into behavior.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

# Ensure root is on sys.path so `from converter.command_line import` works
# when this script is run directly (python converter/skillplus_convert.py).
sys.path.insert(0, str(Path(__file__).parent.parent))

from converter.command_line import split_command
from converter.generic_cli_adapter import validate_json_path
from ybkit import YBSkillLoader, _keys_in_expression, configure_utf8_output


SkillDrafter = Callable[[str, set[str] | None], dict[str, Any] | str]


class ConversionError(RuntimeError):
    """Raised when an Agent draft cannot be extracted or validated."""


def _json_object_at(text: str, start: int) -> dict[str, Any] | None:
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                try:
                    value = json.loads(text[start:index + 1])
                except json.JSONDecodeError:
                    return None
                return value if isinstance(value, dict) else None
    return None


def extract_json_object(text: str) -> dict[str, Any]:
    """Extract the first complete JSON object from Agent output.

    Hermes may append a `session_id:` footer or wrap the answer in a Markdown
    code fence, so callers cannot assume stdout is pure JSON. JSON strings use
    double quotes; treating apostrophes in ordinary prose as quote delimiters
    can otherwise hide the actual object that follows.
    """
    if not isinstance(text, str) or not text.strip():
        raise ConversionError("Agent returned empty output")
    quote = None
    escaped = False
    for index, char in enumerate(text):
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            continue
        if char == "'" and index and text[index - 1].isalnum():
            continue  # contractions and possessives in prose
        if char in ('"', "'"):
            quote = char
            continue
        if char == "{":
            value = _json_object_at(text, index)
            if value is not None:
                return value
    raise ConversionError("Agent output did not contain a complete JSON object")


def _read_source(source: str | Path) -> tuple[Path, str]:
    path = Path(source)
    if path.is_dir():
        path = path / "SKILL.md"
    if not path.is_file():
        raise ConversionError(f"SKILL.md not found: {path}")
    return path, path.read_text(encoding="utf-8")


def _validate_adapter(adapter: Any) -> dict[str, Any] | None:
    if adapter is None:
        return None
    if not isinstance(adapter, dict):
        raise ConversionError("adapter must be an object or null")
    if adapter.get("kind") != "cli_json":
        raise ConversionError("adapter.kind must be 'cli_json' or adapter must be null")
    command = adapter.get("observe_command")
    if not isinstance(command, list) or not command or any(
        not isinstance(part, str) or not part for part in command
    ):
        raise ConversionError("adapter.observe_command must be a non-empty string argv list")
    state_map = adapter.get("state_map")
    if not isinstance(state_map, dict) or not state_map:
        raise ConversionError("adapter.state_map must be a non-empty object")
    for key, rule in state_map.items():
        if not isinstance(key, str) or not key or not isinstance(rule, dict):
            raise ConversionError("adapter.state_map entries must be named objects")
        try:
            validate_json_path(rule.get("path"))
        except ValueError as exc:
            raise ConversionError(f"adapter.state_map.{key}.path is invalid: {exc}") from exc
    prefixes = adapter.get("allowed_prefixes")
    if not isinstance(prefixes, list) or not prefixes:
        raise ConversionError("adapter.allowed_prefixes must be a non-empty list")
    for prefix in prefixes:
        if not isinstance(prefix, list) or not prefix or any(
            not isinstance(part, str) or not part for part in prefix
        ):
            raise ConversionError("each allowed prefix must be a non-empty string argv list")
    flag = adapter.get("resource_flag")
    value = adapter.get("resource_value")
    if (flag is None) != (value is None):
        raise ConversionError("resource_flag and resource_value must be provided together")
    if flag is not None and (not isinstance(flag, str) or not isinstance(value, str) or not value):
        raise ConversionError("resource_flag/resource_value must be non-empty strings")
    for key in ("observe_allow_nonzero", "execution_allow_nonzero"):
        if key in adapter and not isinstance(adapter[key], bool):
            raise ConversionError(f"adapter.{key} must be a boolean")
    scripts = adapter.get("scripts")
    if scripts is not None:
        if not isinstance(scripts, dict):
            raise ConversionError("adapter.scripts must be an object mapping name → path")
        for name, path in scripts.items():
            if not isinstance(name, str) or not name:
                raise ConversionError("adapter.scripts keys must be non-empty strings")
            if not isinstance(path, str) or not path:
                raise ConversionError(f"adapter.scripts.{name} must be a non-empty path string")
    return adapter


def validate_skill_adapter_consistency(skill, adapter: dict[str, Any] | None) -> None:
    """Require every condition key to be produced by the JSON observer."""
    if adapter is None:
        return
    produced = set(adapter["state_map"])
    for action in skill.actions:
        for label, expression in (
            ("pre", action.pre_condition.expression),
            ("post", action.post_condition.expression),
        ):
            missing = _keys_in_expression(expression) - produced
            if missing:
                raise ConversionError(
                    f"action {action.name!r} {label} references keys not produced by "
                    f"adapter.state_map: {', '.join(sorted(missing))}"
                )


def _write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


import re

def _substitute(value: Any, replacements: dict[str, str]) -> Any:
    """Replace placeholder tokens bounded by non-alphanumeric characters.

    A bare substring replace would corrupt unrelated text (e.g. --set a=B
    turns "example" into "exBmple"). Each key must appear as a standalone
    token, not as a substring inside a larger identifier.  All replacements
    are applied in a single pass so values cannot chain (a→b then b→c).
    """
    if isinstance(value, str):
        if not replacements:
            return value
        sorted_keys = sorted(replacements, key=len, reverse=True)
        pattern = re.compile(
            r'(?<![A-Za-z0-9_])(' +
            r'|'.join(re.escape(k) for k in sorted_keys) +
            r')(?![A-Za-z0-9_])'
        )
        return pattern.sub(lambda m: replacements[m.group(0)], value)
    if isinstance(value, list):
        return [_substitute(item, replacements) for item in value]
    if isinstance(value, dict):
        return {key: _substitute(item, replacements) for key, item in value.items()}
    return value


def convert_skill_md(
    source: str | Path,
    output: str | Path,
    *,
    drafter: SkillDrafter,
    known_state_keys: set[str] | None = None,
    name: str | None = None,
    goal: str | None = None,
    include_references: bool = False,
    include_scripts: bool = False,
    force: bool = False,
    substitutions: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Compile one SKILL.md into a validated, portable SkillPlus bundle."""
    source_path, markdown = _read_source(source)
    if include_references:
        references = []
        total = 0
        for path in sorted(source_path.parent.rglob("*.md")):
            if path == source_path or path.name == "NOTICE.md":
                continue
            try:
                content = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            size = len(content)
            if size > 50_000 or total + size > 200_000:
                references.append(f"\n\n---\nSkipped large reference: {path.name} ({size} bytes)\n---\n")
                continue
            total += size
            references.append(f"\n\n---\nReference: {path.name}\n---\n{content}")
        markdown += "".join(references)
    if include_scripts:
        references = []
        scripts_dir = source_path.parent / "scripts"
        total = 0
        if scripts_dir.is_dir():
            for path in sorted(scripts_dir.rglob("*")):
                if not path.is_file() or path.suffix.lower() not in {
                    "", ".py", ".sh", ".bash", ".js", ".ts", ".json", ".toml", ".yaml", ".yml"
                }:
                    continue
                size = path.stat().st_size
                if size > 50_000 or total + size > 200_000:
                    references.append(f"\n\n---\nSkipped large script: {path.name} ({size} bytes)\n---\n")
                    continue
                total += size
                references.append(
                    f"\n\n---\nScript: {path.relative_to(source_path.parent)}\n---\n"
                    f"{path.read_text(encoding='utf-8', errors='replace')}"
                )
        markdown += "".join(references)

    draft = drafter(markdown, known_state_keys)
    if isinstance(draft, str):
        draft = extract_json_object(draft)
    if not isinstance(draft, dict):
        raise ConversionError("drafter must return a JSON object")
    if "skill" not in draft and "actions" in draft:
        draft = {"skill": draft, "adapter": None, "adapter_notes": ""}
    draft = _substitute(draft, substitutions or {})
    skill_data = draft.get("skill")
    if not isinstance(skill_data, dict):
        raise ConversionError("draft.skill must be an object")
    skill_data = dict(skill_data)
    if name:
        skill_data["name"] = name
    if goal:
        skill_data["goal"] = goal
    actions = skill_data.get("actions")
    if isinstance(actions, list):
        action_names = [
            action["name"]
            for action in actions
            if isinstance(action, dict)
            and isinstance(action.get("name"), str)
            and action["name"]
        ]
        order = skill_data.get("fallback_order")
        order = list(order) if isinstance(order, list) else []
        for action_name in action_names:
            if action_name not in order:
                order.append(action_name)
        skill_data["fallback_order"] = order

    skill, error = YBSkillLoader(known_state_keys).load_from_json(json.dumps(skill_data, ensure_ascii=False))
    if skill is None:
        raise ConversionError(f"YBSkill validation failed: {error}")
    adapter = _validate_adapter(draft.get("adapter"))
    validate_skill_adapter_consistency(skill, adapter)
    notes = draft.get("adapter_notes", "")
    if not isinstance(notes, str):
        raise ConversionError("adapter_notes must be a string")

    bundle = {
        "version": 1,
        "source": str(source_path),
        "skill": skill.to_dict(),
        "adapter": adapter,
        "adapter_notes": notes,
    }
    output_path = Path(output)
    if output_path.exists() and not output_path.is_dir():
        raise ConversionError(f"output path is not a directory: {output_path}")
    if output_path.exists() and any(output_path.iterdir()) and not force:
        raise ConversionError(f"output directory is not empty: {output_path}")
    output_path.mkdir(parents=True, exist_ok=True)
    _write_json(output_path / "bundle.json", bundle)
    _write_json(output_path / "skill.json", bundle["skill"])
    if adapter is not None:
        _write_json(output_path / "adapter.json", adapter)
    readme = (
        f"# {bundle['skill']['name']}\n\n"
        f"Goal: {bundle['skill']['goal']}\n\n"
        f"Source: `{source_path}`\n\n"
        f"Adapter: `{adapter['kind'] if adapter else 'none'}`\n\n"
        "Validate the bundle:\n\n"
        "```bash\n"
         f"python converter/run_skill_bundle.py \"{output_path}\"\n"
        "```\n\n"
        "Execute once (explicit opt-in):\n\n"
        "```bash\n"
         f"python converter/run_skill_bundle.py \"{output_path}\" --execute --allow-execution\n"
        "```\n"
    )
    if notes:
        readme += f"\n## Adapter notes\n\n{notes}\n"
    (output_path / "README.md").write_text(readme, encoding="utf-8")
    return bundle


HERMES_CHAT_ARGS = [
    "chat",
    "--query-file",
    "-",
    "--oneshot",
    "--quiet",
    "--max-turns",
    "1",
    "--ignore-rules",
]
DEFAULT_HERMES_COMMAND = ["hermes", *HERMES_CHAT_ARGS]


def _scratch_dir() -> Path:
    hermes_home = os.environ.get("HERMES_HOME")
    tmpdir = os.environ.get("TMPDIR")
    return (
        Path(hermes_home) / "cache" / "scratch"
        if hermes_home
        else Path(tmpdir) if tmpdir else Path.cwd() / ".cache" / "scratch"
    )


STAGE_MARKER = ".skillplus-stage.json"


def _stage_directory(source: Path, target: Path, required_file: str | None = None) -> Path:
    if "windowsapps" not in str(source).lower():
        return source
    try:
        signature = {
            "source": str(source.resolve()),
            "mtime_ns": source.stat().st_mtime_ns,
        }
    except OSError as exc:
        raise ConversionError(f"cannot inspect staged source {source}: {exc}") from exc
    if target.is_dir():
        try:
            marker = json.loads((target / STAGE_MARKER).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            marker = None
        if marker == signature and (required_file is None or (target / required_file).is_file()):
            return target
    if target.exists():
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.tmp-{os.getpid()}")
    if temporary.exists():
        shutil.rmtree(temporary)
    try:
        shutil.copytree(source, temporary)
        (temporary / STAGE_MARKER).write_text(
            json.dumps(signature, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        temporary.rename(target)
    except OSError as exc:
        if temporary.exists():
            shutil.rmtree(temporary, ignore_errors=True)
        raise ConversionError(f"cannot stage {source} outside WindowsApps: {exc}") from exc
    return target


def _relocate_python(python_path: Path) -> Path:
    """Copy the MSIX Python runtime out of WindowsApps for CreateProcess."""
    if "windowsapps" not in str(python_path).lower():
        return python_path
    target = _scratch_dir() / "hermes-python-runtime" / python_path.parent.name
    return _stage_directory(python_path.parent, target, required_file="python.exe") / "python.exe"


DRAFTER_BOOTSTRAP = '''"""Minimal UTF-8 bootstrap for the SkillPlus Agent drafter."""
import os
import sys
if os.name == "nt":
    os.environ.setdefault("PYTHONUTF8", "1")
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    for name in ("stdout", "stderr", "stdin"):
        stream = getattr(sys, name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
'''


def _drafter_bootstrap_dir() -> Path:
    target = _scratch_dir() / "hermes-drafter-bootstrap"
    target.mkdir(parents=True, exist_ok=True)
    path = target / "hermes_bootstrap.py"
    if not path.exists():
        path.write_text(DRAFTER_BOOTSTRAP, encoding="utf-8")
    return target


def _bundled_hermes_command(executable: str | None = None) -> tuple[list[str], dict[str, str]] | None:
    """Resolve the MSIX payload without executing the protected launcher."""
    payloads = []
    if executable:
        payloads.append(Path(executable).parent.parent)
    roots = [Path("A:/WindowsApps"), Path("C:/Program Files/WindowsApps")]
    for root in roots:
        if root.is_dir():
            payloads.extend(
                package / "app" / "resources" / "agent-payload"
                for package in root.glob("NousResearch.HermesBundledCanary_*")
            )
    for payload in payloads:
        python_candidates = list((payload / "tools").glob("python-*/python.exe"))
        source = payload / "hermes-agent"
        site_packages = payload / "venv" / "Lib" / "site-packages"
        if not python_candidates or not source.is_dir() or not site_packages.is_dir():
            continue
        env = os.environ.copy()
        existing = env.get("PYTHONPATH", "")
        package_name = payload.parent.parent.parent.name
        staged_site = _stage_directory(
            site_packages,
            _scratch_dir() / "hermes-venv-site-packages" / package_name / "site-packages",
        )
        bootstrap = _drafter_bootstrap_dir()
        env["PYTHONPATH"] = os.pathsep.join(
            part for part in (str(bootstrap), str(source), str(staged_site), existing) if part
        )
        env["PYTHONNOUSERSITE"] = "1"
        return [str(_relocate_python(python_candidates[0])), "-m", "hermes_cli.main", *HERMES_CHAT_ARGS], env
    return None


def _default_hermes_command() -> tuple[list[str], dict[str, str] | None]:
    executable = shutil.which("hermes")
    if executable and "WindowsApps" not in executable:
        return [executable, *HERMES_CHAT_ARGS], None
    bundled = _bundled_hermes_command(executable)
    if bundled is not None:
        return bundled
    if executable:
        return [executable, *HERMES_CHAT_ARGS], None
    return list(DEFAULT_HERMES_COMMAND), None


def build_conversion_prompt(markdown: str, known_state_keys: set[str] | None = None) -> str:
    """Build the strict JSON contract sent to the Agent drafter."""
    keys = sorted(known_state_keys or set())
    return f"""You compile a market/Agent SKILL.md into a SkillPlus bundle.
Return ONLY one JSON object. Do not use Markdown fences and do not call tools.

JSON shape:
{{
  "skill": {{
    "name": "snake_case_name",
    "goal": "observable goal",
    "actions": [
      {{
        "name": "action_name",
        "kind": "shell",
        "params": {{"command": "argv command as one string"}},
        "pre": "true",
        "post": "state_key == expected_value",
        "timeout": 5.0,
        "poll_interval": 0.2
      }}
    ],
    "fallback_order": ["action_name"],
    "sub_skills": []
  }},
  "adapter": {{
    "kind": "cli_json",
    "observe_command": ["program", "read-only", "subcommand"],
    "state_map": {{
      "state_key": {{"path": "$.json.path", "default": "optional"}}
    }},
    "allowed_prefixes": [["program", "allowed", "subcommand"]],
    "resource_flag": "optional-flag",
    "resource_value": "optional-fixed-resource",
    "observe_allow_nonzero": false,
    "execution_allow_nonzero": false,
    "scripts": {{
      "script_name": "scripts/script_name.py"
    }}
  }},
  "adapter_notes": "short explanation, or why adapter is null"
}}

Rules:
- `fallback_order` must list every intended action name in execution order; never leave it empty when actions exist.
- Preserve the source Skill's intent. Prefer the smallest observable, read-only workflow.
- `post` must be an evidence condition over state keys produced by `adapter.state_map`.
- Condition grammar is only `key ==|!=|>=|<=|>|< literal` joined by `&&`/`||`.
  Literals are `true`, `false`, numbers, or quoted strings. Never use `null`,
  arrays, function calls, or Python expressions.
- `adapter.observe_command` must emit JSON on stdout; action commands may emit human-readable output.
- Script actions: use `kind: "script"` with `params: {{"script": "name", "args": ["arg1", "arg2"]}}`.
  `script` names an entry in the adapter's `scripts` mapping; optional `args` must be
  a string array and are passed as positional argv values to the script. Nonzero exit
  status fails the action even if stdout is JSON. Successful scripts must emit a JSON
  object on stdout. Scripts are first-class convergence products alongside YBSkill.
- If a documented command uses a nonzero exit code to signal an analyzed result
  (for example a report containing failed tests), set `observe_allow_nonzero`
  and/or `execution_allow_nonzero` to true. JSON is still required for observation.
- Prefer direct argv execution. Do not wrap commands in `bash -c`, `sh -c`, or
  `python -c` when the Skill documents a script; invoke the script with its
  interpreter directly (for example `python scripts/pwrun doctor --json`).
  Avoid `python3` on Windows; use `python` or an explicit placeholder.
- Use `kind: "shell"` only when the action is a CLI command. Put the full command in `params.command`.
- `adapter` may be null when no safe generic CLI/JSON adapter can represent the Skill.
- If the command targets a repo/account/project/environment, set resource_flag/resource_value
  so execution cannot be redirected to a different resource than observation. If the target is
  unknown, use an explicit placeholder such as OWNER/REPO and mention it in adapter_notes.
- `allowed_prefixes` must be narrow argv prefixes, never an empty list or a wildcard.
- JSON paths start at `$` and may use `.key` and `[0]` segments.
- Do not claim the task is already complete; success is decided later by reality.
- known_state_keys: {json.dumps(keys, ensure_ascii=False)}

SOURCE SKILL.md:
{markdown}
"""


class HermesCommandDrafter:
    """Agent drafter backed by a non-interactive Hermes CLI command."""

    def __init__(
        self,
        command: list[str] | None = None,
        timeout: float = 180.0,
        runner: Callable[..., subprocess.CompletedProcess] | None = None,
    ) -> None:
        if command is None:
            self._command, self._env = _default_hermes_command()
        else:
            self._command = list(command)
            self._env = None
        self._timeout = timeout
        self._runner = runner or subprocess.run

    def __call__(self, markdown: str, known_state_keys: set[str] | None = None) -> dict[str, Any]:
        prompt = build_conversion_prompt(markdown, known_state_keys)
        try:
            result = self._runner(
                self._command,
                input=prompt,
                capture_output=True,
                text=True,
                timeout=self._timeout,
                shell=False,
                env=self._env,
            )
        except Exception as exc:
            raise ConversionError(f"Agent drafter failed to run: {exc}") from exc
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise ConversionError(f"Agent drafter exited {result.returncode}: {detail}")
        return extract_json_object(result.stdout)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Convert a SKILL.md into a validated SkillPlus bundle.",
    )
    parser.add_argument("source", help="SKILL.md file or Skill directory")
    parser.add_argument("--out", "-o", default="", help="output directory")
    parser.add_argument("--name", default="", help="override generated skill name")
    parser.add_argument("--goal", default="", help="override generated goal")
    parser.add_argument(
        "--state-key",
        action="append",
        default=[],
        help="closed state vocabulary key (repeatable)",
    )
    parser.add_argument("--include-references", action="store_true")
    parser.add_argument("--include-scripts", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument(
        "--set",
        dest="substitutions",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="replace a placeholder in the generated bundle (repeatable)",
    )
    parser.add_argument("--timeout", type=float, default=180.0)
    parser.add_argument(
        "--drafter-command",
        default="",
        help="Agent command; prompt is sent on stdin (default: hermes chat)",
    )
    args = parser.parse_args(argv)
    configure_utf8_output()
    source = Path(args.source)
    output = Path(args.out) if args.out else Path("converted") / (
        source.stem if source.is_file() else source.name
    )
    command = split_command(args.drafter_command) if args.drafter_command else None
    substitutions = {}
    for item in args.substitutions:
        if "=" not in item:
            parser.error("--set expects KEY=VALUE")
        key, value = item.split("=", 1)
        if not key:
            parser.error("--set key must not be empty")
        substitutions[key] = value
    drafter = HermesCommandDrafter(command=command, timeout=args.timeout)
    try:
        bundle = convert_skill_md(
            source,
            output,
            drafter=drafter,
            known_state_keys=set(args.state_key) or None,
            name=args.name or None,
            goal=args.goal or None,
            include_references=args.include_references,
            include_scripts=args.include_scripts,
            force=args.force,
            substitutions=substitutions,
        )
    except ConversionError as exc:
        print(f"Conversion failed: {exc}")
        return 1
    adapter = bundle["adapter"]["kind"] if bundle["adapter"] else "none"
    print(f"Converted: {bundle['skill']['name']}")
    print(f"Goal: {bundle['skill']['goal']}")
    print(f"Adapter: {adapter}")
    print(f"Output: {output.resolve()}")
    if bundle["adapter"] is None:
        print("Note: no generic CLI/JSON adapter was generated; see adapter_notes.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
