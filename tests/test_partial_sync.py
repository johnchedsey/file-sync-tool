"""Granular approval: run only some change categories."""

import os

import pytest
from conftest import T0

from filesync import history
from filesync.planner import ACTION_CATEGORIES


def _scenario(env):
    env.s("keep.jpg", b"K")
    env.s("changed.jpg", b"v1")
    env.s("gone.jpg", b"GONE")
    env.s("Old/x.jpg", b"OLDX", mtime=T0 + 7)
    env.run()
    env.s("changed.jpg", b"v2-new", mtime=T0 + 100)
    os.remove(os.path.join(env.src, "gone.jpg"))
    os.makedirs(os.path.join(env.src, "Paris"))
    os.rename(os.path.join(env.src, "Old", "x.jpg"), os.path.join(env.src, "Paris", "x.jpg"))
    os.rmdir(os.path.join(env.src, "Old"))
    env.s("new.jpg", b"NEWFILE")


def test_only_new_files(env):
    _scenario(env)
    out = env.run(only={"new"})
    assert out.status == history.OK
    d = out.result.done
    assert (d["copied"], d["updated"], d["moved"], d["quarantined"]) == (1, 0, 0, 0)
    assert "new.jpg" in env.dst_files() and "gone.jpg" in env.dst_files()
    assert env.read_dst("changed.jpg") == b"v1"
    assert "Partial sync, only: new files" in out.message and "not approved yet" in out.message
    assert out.summary["only"] == ["new"]
    # the remaining changes are still offered next time
    pr = env.preview()
    assert len(pr.plan.updates) == 1 and len(pr.plan.quarantines) == 1 and len(pr.plan.moves) == 1


def test_only_updates_quarantines_old_versions_only(env):
    _scenario(env)
    out = env.run(only={"updated"})
    d = out.result.done
    assert (d["updated"], d["quarantined"]) == (1, 0)
    assert env.read_dst("changed.jpg") == b"v2-new"
    assert "gone.jpg" in env.dst_files()


def test_several_categories(env):
    _scenario(env)
    out = env.run(only={"moved", "quarantine_deleted", "folders_remove", "folders_create"})
    d = out.result.done
    assert (d["moved"], d["quarantined"], d["copied"], d["updated"]) == (1, 1, 0, 0)
    assert os.path.join("Paris", "x.jpg") in env.dst_files()
    assert not os.path.exists(os.path.join(env.dst, "Old"))
    assert "gone.jpg" not in env.dst_files()


def test_all_categories_equals_full_run(env):
    _scenario(env)
    out = env.run(only=set(ACTION_CATEGORIES))
    assert env.preview().plan.is_empty
    assert out.status == history.OK


def test_mass_delete_gate_only_when_quarantine_approved(env):
    for i in range(20):
        env.s(f"f{i}.jpg", f"content {i}".encode())
    env.run()
    for i in range(1, 20):
        os.remove(os.path.join(env.src, f"f{i}.jpg"))
    env.s("brand_new.jpg", b"fresh")
    # approving only new files is fine even though the plan would trip the mass-removal stop
    out = env.run(only={"new"})
    assert out.status == history.OK and "brand_new.jpg" in env.dst_files()
    assert len(env.dst_files()) == 21
    # approving quarantine still needs the explicit confirmation
    assert env.run(only={"quarantine_deleted"}).status == history.NEEDS_REVIEW
    assert env.run(only={"quarantine_deleted"}, allow_mass_delete=True).status == history.OK
    assert env.dst_files() == {"f0.jpg", "brand_new.jpg"}


def test_space_check_uses_only_approved_changes(env, monkeypatch):
    from conftest import fake_usage

    from filesync import space

    env.s("a.jpg", b"A")
    env.run()
    env.s("big.bin", b"x" * 5000)
    os.remove(os.path.join(env.src, "a.jpg"))
    env.s("keep.txt", b"k")

    def tiny(path):
        u = fake_usage(1, 0)(path)
        return type(u)(u.total, u.total - 100, 100)  # 100 bytes free

    monkeypatch.setattr(space.shutil, "disk_usage", tiny)
    assert env.run().status == history.ABORTED  # copying everything doesn't fit
    out = env.run(only={"quarantine_deleted"})  # quarantining needs no space
    assert out.status in (history.OK, history.WARNINGS), out.message
    assert "a.jpg" not in env.dst_files()


def test_unknown_category_rejected(env):
    env.s("a.jpg")
    with pytest.raises(ValueError):
        env.preview().plan.restricted({"everything"})


def test_cli_only(env, capsys):
    from filesync import cli

    _scenario(env)
    with env.source_unchanged():
        assert cli.main(["run", "music", "--only", "new,moved"]) == 0
        assert cli.main(["run", "music", "--only", "bogus"]) == 2
    assert "new.jpg" in env.dst_files() and "gone.jpg" in env.dst_files()
