"""Quarantining more files than the per-run limit, in reviewed batches."""

import os

from filesync import history, planner
from filesync.planner import Quarantine
from filesync.scanner import FileEntry


def q(rel):
    return Quarantine(FileEntry(rel, 1, 0, 0))


def test_batches_respect_limit_and_keep_folders_together():
    qs = [q(f"Album{a}\\t{t}.mp3") for a in range(5) for t in range(4)]  # 5 folders x 4 files
    batches = planner.quarantine_batches(qs, 10)
    assert [len(b) for b in batches] == [8, 8, 4]
    for b in batches:
        folders = {os.path.dirname(x.old.rel) for x in b}
        assert all(sum(1 for y in qs if os.path.dirname(y.old.rel) == f) == sum(1 for y in b if os.path.dirname(y.old.rel) == f) for f in folders)
    assert sorted(x.old.rel for b in batches for x in b) == sorted(x.old.rel for x in qs)


def test_folder_bigger_than_limit_is_split():
    qs = [q(f"Huge\\{i:03}.jpg") for i in range(25)] + [q("Small\\a.jpg")]
    batches = planner.quarantine_batches(qs, 10)
    assert [len(b) for b in batches] == [10, 10, 6]
    assert all(len(b) <= 10 for b in batches)


def _many_deleted(env, keep=1, total=40):
    for i in range(total):
        env.s(f"Folder{i // 5}\\f{i}.jpg", f"content {i}".encode())
    env.run()
    for i in range(keep, total):
        os.remove(os.path.join(env.src, f"Folder{i // 5}\\f{i}.jpg"))
    env.cfg.settings.max_delete_count = 10
    env.cfg.settings.max_delete_percent = 0


def test_batch_within_limit_runs_without_confirmation(env):
    _many_deleted(env)
    pr = env.preview()
    assert pr.mass_delete and pr.quarantine_limit == 10 and len(pr.plan.quarantines) == 39
    batches = planner.quarantine_batches(pr.plan.quarantines, pr.quarantine_limit)
    assert all(len(b) <= 10 for b in batches)

    seen = 0
    for _ in range(10):  # review + run each batch until done
        pr = env.preview()
        if not pr.plan.quarantines:
            break
        batch = planner.quarantine_batches(pr.plan.quarantines, pr.quarantine_limit)[0]
        out = env.run(only={"quarantine_deleted"}, quarantine_rels={x.old.rel for x in batch},
                      expected_summary=pr.plan.signature())
        assert out.status == history.OK, out.message
        assert out.result.done["quarantined"] == len(batch) <= 10
        seen += len(batch)
    assert seen == 39
    assert env.dst_files() == {os.path.join("Folder0", "f0.jpg")}


def test_batch_larger_than_limit_still_needs_confirmation(env):
    _many_deleted(env)
    pr = env.preview()
    too_big = {x.old.rel for x in pr.plan.quarantines[:20]}
    out = env.run(only={"quarantine_deleted"}, quarantine_rels=too_big)
    assert out.status == history.NEEDS_REVIEW
    assert len(env.dst_files()) == 40


def test_scheduled_run_still_stops(env):
    _many_deleted(env)
    out = env.run(trigger="scheduled")
    assert out.status == history.NEEDS_REVIEW and len(env.dst_files()) == 40


def test_cli_batch(env, capsys):
    from filesync import cli, config as config_mod

    _many_deleted(env)
    config_mod.save(env.cfg)
    with env.source_unchanged():
        assert cli.main(["run", "music", "--only", "quarantine_deleted", "--batch"]) == 0
    out = capsys.readouterr().out
    assert "batch 1 of" in out
    assert 40 - len(env.dst_files()) <= 10 and len(env.dst_files()) < 40
