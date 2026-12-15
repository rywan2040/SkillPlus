import pytest

from ybkit import YBContextFingerprint, YBFilePropositionStore
from ybkit.engine.feedback import YBFeedbackItem


@pytest.mark.parametrize("closed", [True, False])
def test_first_terminal_decision_survives_stale_writes(tmp_path, closed):
    path = tmp_path / "p.ndjson"
    a, b = YBFilePropositionStore(path), YBFilePropositionStore(path)
    key = a.find_or_create_open(YBContextFingerprint("goal", {})).identifier
    old = b.snapshot()[0]
    if closed:
        assert a.converge_once(key, "done")
    else:
        a.mark_abandoned(key, "limit")
    before = a.snapshot()[0].to_dict()
    b.update(old)
    b.register_open_proposition(old)
    b.mark_abandoned(key, "late")
    b.mark_converged(key, "late")
    assert a.snapshot()[0].to_dict() == before


def test_two_writers_preserve_feedback_recall_and_attempts(tmp_path):
    path = tmp_path / "p.ndjson"
    a, b = YBFilePropositionStore(path), YBFilePropositionStore(path)
    first = a.find_or_create_open(YBContextFingerprint("goal", {}))
    second = b.snapshot()[0]
    a.mark_recalled(first.identifier)
    recalled = a.snapshot()[0].last_recalled_at
    a.find_or_create_open(YBContextFingerprint("goal", {}, ["extra"]))
    for store, p, command in [(a, first, "one"), (b, second, "two")]:
        p.feedback.add(YBFeedbackItem({"command": command}, "ready", "execution_failed"))
        p.convergence_attempts += 1
        p.confidence *= 0.85
        store.update(p)
    b.update(second)  # resubmitting a committed snapshot adds no attempt
    result = b.snapshot()[0]
    assert result.feedback.rejected_commands() == ["one", "two"]
    assert result.convergence_attempts == 2
    assert result.confidence == pytest.approx(0.85 ** 2)
    assert result.fingerprint.attempted_actions == ["extra"]
    assert result.last_recalled_at == recalled
    assert result.opened_at == first.opened_at


def test_bad_lines_survive_multiple_writes(tmp_path):
    path = tmp_path / "p.ndjson"
    store = YBFilePropositionStore(path)
    key = store.find_or_create_open(YBContextFingerprint("goal", {})).identifier
    broken = ['  {"id":"partial"  ', "null", '{"goal":"no id"}']
    with path.open("a", encoding="utf-8") as out:
        out.write("\n".join(broken))
    store.mark_recalled(key)
    store.mark_converged(key, "done")
    assert [p.identifier for p in store.snapshot()] == [key]
    assert path.read_text(encoding="utf-8").split("\n")[1:4] == broken
