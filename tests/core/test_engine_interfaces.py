import typing

import ybkit
from ybkit.engine import interfaces
from ybkit.engine.executor import YBSkillExecutor


def test_public_imports_share_implementations():
    for name in ybkit.core.__all__:
        assert getattr(ybkit, name) is getattr(ybkit.core, name)
    assert YBSkillExecutor is ybkit.YBSkillExecutor
    assert typing.get_type_hints(YBSkillExecutor.__init__)['store'] is interfaces.PropositionStore
    assert typing.get_type_hints(ybkit.YBBehaviorCandidate)['behavior'] == ybkit.YBBehavior | None


def test_default_ports_and_memory_trace(tmp_path):
    assert issubclass(ybkit.YBFilePropositionStore, interfaces.PropositionStore)
    assert issubclass(ybkit.YBBehaviorRegistry, interfaces.BehaviorRegistry)
    assert issubclass(ybkit.YBConvergenceScheduler, interfaces.Convergence)
    assert issubclass(ybkit.YBTraceLog, interfaces.TraceSink)

    class MemoryTrace:
        def append(self, **fields):
            self.last = fields

    class World:
        def observe(self):
            return ybkit.YBSkillState(), None

    trace = MemoryTrace()
    assert isinstance(trace, interfaces.TraceSink)
    executor = YBSkillExecutor(World(), World(), ybkit.YBFilePropositionStore(tmp_path / 'issues'),
                               ybkit.YBBehaviorRegistry(), None, trace)
    skill = ybkit.YBSkill.from_dict(dict(name='example', goal='example', actions=[], fallback_order=[]))
    result = executor.run_skill(skill)
    assert trace.last['outcome'] == result[0] == 'Suspended'
    assert trace.last['proposition_id'] == result[2]
