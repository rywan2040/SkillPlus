import json
from unittest.mock import patch

import pytest

from ybkit.core import (YBBehaviorRegistry, YBBehaviorStatus, YBContextFingerprint,
                        YBSkill, YBSkillBehavior)


def child(value):
    base = YBSkillBehavior(YBSkill(goal="demo"))
    return base.spawn({"action_params": {"value": value}, "verify_expr": "done == true"}, goal="demo")


def test_skill_status_survives_restart_and_explicit_empty_filter(tmp_path):
    path = tmp_path / "memory"
    r = YBBehaviorRegistry(path)
    fp = YBContextFingerprint("demo", {})
    r.register(YBSkillBehavior(YBSkill(goal="demo")))
    loaded = YBBehaviorRegistry(path)
    assert loaded.behaviors_for_fingerprint(fp) == loaded.behaviors() != []
    assert loaded.behaviors_for_fingerprint(fp, set()) == []
    loaded.reject(loaded.behaviors()[0])
    assert YBBehaviorRegistry(path).behaviors()[0].status == YBBehaviorStatus.REJECTED
    legacy = json.loads(path.read_text())
    del legacy["status"]
    path.write_text(json.dumps(legacy))
    assert not YBBehaviorRegistry(path).behaviors_for_fingerprint(fp)


def test_failed_registration_does_not_leak_into_next_save(tmp_path):
    path = tmp_path / "memory"
    r = YBBehaviorRegistry(path)
    with patch("os.replace", side_effect=OSError), pytest.raises(OSError):
        r.register_provisional(child(1))
    assert r.behaviors() == []
    r.register_provisional(child(2))
    assert YBBehaviorRegistry(path).behaviors()[0].action.params == {"value": 2}


@pytest.mark.parametrize("change", ["register", "promote_branch", "reject_branch", "reject", "merge", "grow"])
def test_failed_write_restores_live_behavior_and_branch(tmp_path, change):
    path = tmp_path / "memory"
    r = YBBehaviorRegistry(path)
    b = child(1)
    r.register_provisional(b)
    branch = b.branches[0]
    before = path.read_bytes()
    with patch("os.replace", side_effect=OSError), pytest.raises(OSError):
        if change == "register":
            b.passed_branch = branch
            r.register(b)
        elif change == "merge":
            r.register_provisional(child(2))
        elif change == "grow":
            b.grow_branch({"action_params": {"value": 2}, "verify_expr": "new_key == true"})
            r.save()
        elif change == "reject":
            r.reject(b)
        else:
            getattr(r, change)(b, branch)
    assert r.behaviors() == [b]
    assert len(b.branches) == 1 and b.branches[0] is branch
    assert b.status == branch.status == YBBehaviorStatus.PROVISIONAL
    assert b.passed_branch is None
    assert path.read_bytes() == before
    r.save()
    assert path.read_bytes() == before


def test_unreadable_records_survive_repeated_updates(tmp_path):
    path = tmp_path / "memory"
    YBBehaviorRegistry(path).register_provisional(child(1))
    damaged = ['  {"type":"seed"  ', "null", '{"type":"future"}']
    with path.open("a") as stream:
        stream.write("\n".join(damaged))
    r = YBBehaviorRegistry(path)
    r.reject(r.behaviors()[0])
    r.save()
    assert path.read_text().split("\n")[1:4] == damaged
    assert YBBehaviorRegistry(path).behaviors()[0].status == YBBehaviorStatus.REJECTED
