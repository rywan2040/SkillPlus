"""Validate or execute a bundle produced by skillplus_convert.py."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from converter.generic_cli_adapter import build_cli_json_adapter
from converter.skillplus_convert import (
    ConversionError,
    _validate_adapter,
    validate_skill_adapter_consistency,
)
from ybkit.subskills import build_sub_skill_provider
from ybkit import (
    YBAutonomousConvergence,
    YBBehaviorRegistry,
    YBCollaborativeConvergence,
    YBClarificationSink,
    YBConvergenceScheduler,
    YBFilePropositionStore,
    YBSkillExecutor,
    YBSkillLoader,
    YBTraceLog,
    configure_utf8_output,
)


class NoHumanSink(YBClarificationSink):
    def ask(self, question: str, proposition_id: str):
        return None


def _prepare_bundle(path: str | Path):
    root = Path(path)
    bundle_path = root / "bundle.json" if root.is_dir() else root
    try:
        bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read bundle {bundle_path}: {exc}") from exc
    if not isinstance(bundle, dict) or bundle.get("version") != 1:
        raise ValueError("bundle.version must be 1")
    skill, error = YBSkillLoader().load_from_json(json.dumps(bundle.get("skill"), ensure_ascii=False))
    if skill is None:
        raise ValueError(f"bundle skill is invalid: {error}")
    try:
        adapter = _validate_adapter(bundle.get("adapter"))
        validate_skill_adapter_consistency(skill, adapter)
    except ConversionError as exc:
        raise ValueError(str(exc)) from exc
    provider = build_sub_skill_provider(
        bundle_path.parent / "sub_skills",
        lambda child: validate_skill_adapter_consistency(child, adapter),
    )
    try:
        for name in skill.sub_skills:
            provider(name)
    except (ConversionError, ValueError) as exc:
        raise ValueError(f"Sub-skill validation failed: {exc}") from exc
    return bundle, skill, provider


def load_bundle(path: str | Path) -> dict:
    return _prepare_bundle(path)[0]


def run_bundle(
    path: str | Path,
    *,
    execute: bool = False,
    allow_execution: bool = False,
    workspace: str | Path | None = None,
    runner=None,
) -> int:
    try:
        bundle, skill, sub_skill_provider = _prepare_bundle(path)
    except ValueError as exc:
        print(f"Bundle validation failed: {exc}")
        return 1
    skill_data = bundle["skill"]
    print(f"Bundle: {skill_data['name']}")
    print(f"Goal: {skill_data['goal']}")
    print(f"Adapter: {bundle['adapter']['kind'] if bundle['adapter'] else 'none'}")
    if not execute:
        print("Validation only. Re-run with --execute --allow-execution to execute once.")
        return 0
    if not allow_execution:
        print("Execution blocked: pass --allow-execution to acknowledge running generated commands.")
        return 2
    if bundle["adapter"] is None:
        print("Execution blocked: this bundle has no generic CLI/JSON adapter.")
        return 2

    root = Path(path)
    bundle_root = root if root.is_dir() else root.parent
    workspace = Path(workspace) if workspace else (
        bundle_root / "workspace"
    )
    from ybkit.workspace import Workspace
    paths = Workspace.open(workspace)
    components = build_cli_json_adapter(bundle["adapter"], runner=runner)
    store = YBFilePropositionStore(paths.propositions)
    registry = YBBehaviorRegistry(paths.behaviors)
    trace = YBTraceLog(paths.trace)
    scheduler = YBConvergenceScheduler(
        YBAutonomousConvergence(registry=registry),
        YBCollaborativeConvergence(NoHumanSink()),
        store,
        max_attempts=1,
        registry=registry,
    )
    executor = YBSkillExecutor(
        perception=components["perception"],
        execution=components["execution"],
        store=store,
        registry=registry,
        convergence=scheduler,
        trace=trace,
    )
    executor.set_sub_skill_provider(sub_skill_provider)
    try:
        outcome, failure, proposition_id = executor.run_skill(skill)
    except Exception as exc:
        print(f"Execution failed: {type(exc).__name__}: {exc}")
        return 1
    print(f"Outcome: {outcome}")
    if failure is not None:
        print(f"Failure: {failure.type}")
    if proposition_id:
        print(f"Proposition: {proposition_id}")
    return 0 if outcome in ("Succeeded", "Converged") else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate or execute a SkillPlus bundle.")
    parser.add_argument("bundle", help="bundle directory or bundle.json")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--allow-execution", action="store_true")
    parser.add_argument("--workspace", default="")
    args = parser.parse_args(argv)
    configure_utf8_output()
    return run_bundle(
        args.bundle,
        execute=args.execute,
        allow_execution=args.allow_execution,
        workspace=args.workspace or None,
    )


if __name__ == "__main__":
    raise SystemExit(main())
