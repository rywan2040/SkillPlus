"""Check legacy imports without running demo entry points."""
from importlib import import_module

from ybkit import evolution
from ybkit.evolution import behavior, data, learning


def test_evolution_public_exports():
    groups = {
        data: 'Dataset History Observation Proposal Review Step Verdict enrich observations EvidenceExchange',
        behavior: ('Checkpoints Evolution Observer Planner Program SQLiteCheckpoints Verifier '
                   'skill_program confirm_environment recall SynthesisResult run_behavior synthesize'),
        learning: 'evaluate_quality measure suggest',
    }
    for group, names in groups.items():
        for name in names.split():
            assert name in evolution.__all__ and name in group.__all__
            assert getattr(evolution, name) is getattr(group, name), name


def test_demo_modules_share_implementations():
    groups = {
        'basic': 'demo_bootstrap demo_deploy demo_feedback demo_no_human',
        'environments': 'main main_windows main_http demo_skill_adapter',
        'experiments': ('evolution evolution_adaptation evolution_benchmark evolution_evidence '
                        'evolution_recall evolution_pipeline'),
    }
    for group, names in groups.items():
        for name in names.split():
            assert import_module(f'demos.{name}') is import_module(f'demos.{group}.{name}'), name
