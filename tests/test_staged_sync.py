"""Staged sync: stage 1 (clear) frees space before stage 2 (write)."""

import os

from conftest import T0, fake_usage

from filesync import history, space
from filesync.dest import DestWriter
from filesync.quarantine import QuarantineStore


def _scenario(env):
    env.s("keep.jpg", b"K")
    env.s("changed.jpg", b"v1")
    env.s("gone.bin", b"G" * 8000)
    env.s("Old/x.jpg", b"OLDX", mtime=T0 + 7)
    env.run()
    env.s("changed.jpg", b"v2-new", mtime=T0 + 100)
    os.remove(os.path.join(env.src, "gone.bin"))
    os.makedirs(os.path.join(env.src, "Paris"))
    os.rename(os.path.join(env.src, "Old", "x.jpg"), os.path.join(env.src, "Paris", "x.jpg"))
    os.rmdir(os.path.join(env.src, "Old"))
    env.s("new.bin", b"N" * 3000)


def test_clear_phase_writes_no_data(env):
    _scenario(env)
    out = env.run(phase="clear")
    d = out.result.done
    assert (d["quarantined"], d["moved"], d["folders_removed"]) == (1, 1, 1)
    assert (d["copied"], d["updated"], d["bytes_copied"]) == (0, 0, 0)
    assert "Quarantine step done" in out.message
    assert "new.bin" not in env.dst_files() and env.read_dst("changed.jpg") == b"v1"


def test_write_phase_after_clear(env):
    _scenario(env)
    pr = env.preview()
    sig = pr.plan.signature()
    assert env.run(phase="clear", expected_summary=sig).status == history.OK
    out = env.run(phase="write", expected_summary=sig)  # same preview signature still valid for stage 2
    assert out.status == history.OK, out.message
    assert out.result.done["copied"] == 1 and out.result.done["updated"] == 1
    assert env.preview().plan.is_empty
    # the write step of an all-approved staged sync is not "partial"
    assert out.message.startswith("Writes completed: 1 New, 1 Updated") and "Partial" not in out.message
    assert "not approved" not in out.message


def test_low_space_warning_says_why(env, monkeypatch):
    """Below the free-space reserve: WARNINGS, with the reason in the message (not '0 items skipped')."""
    _scenario(env)
    env.cfg.settings.reserve_min_gb = 0
    env.cfg.settings.reserve_percent = 10
    _tight_disk(monkeypatch, env, lambda: 20_000)  # total ~1 GB, so 10% reserve isn't met
    sig = env.preview().plan.signature()
    env.run(phase="clear", expected_summary=sig)
    out = env.run(phase="write", expected_summary=sig)
    assert out.status == history.WARNINGS
    assert "Low space" in out.message and "reserve" in out.message
    assert "items skipped" not in out.message and "Partial" not in out.message


def test_full_run_does_clear_steps_before_writing(env, monkeypatch):
    """Phase 'all': the log shows every quarantine/move before the first copy or update."""
    _scenario(env)
    out = env.run()
    with open(out_log(env, out.run_id), encoding="utf-8") as f:
        actions = [ln.split()[3] for ln in f if ln.split()[3:4] and ln.split()[3] in ("QUARANTINE", "MOVE", "RMDIR", "UPDATE", "COPY")]
    first_write = min(i for i, a in enumerate(actions) if a in ("UPDATE", "COPY"))
    assert all(a in ("QUARANTINE", "MOVE", "RMDIR") for a in actions[:first_write])
    assert not any(a in ("QUARANTINE", "MOVE", "RMDIR") for a in actions[first_write:])


def out_log(env, run_id):
    return env.conn.execute("SELECT log_path FROM runs WHERE id=?", (run_id,)).fetchone()[0]


def _tight_disk(monkeypatch, env, free_fn):
    def u(path):
        x = fake_usage(1, 0)(path)
        return type(x)(x.total, x.total - free_fn(), free_fn())

    monkeypatch.setattr(space.shutil, "disk_usage", u)


def test_fits_only_after_review_is_amber_not_blocking(env, monkeypatch):
    _scenario(env)
    _tight_disk(monkeypatch, env, lambda: 2000)  # new.bin (3000) + update need ~6 KB with temp space; gone.bin (8000) would free enough
    pr = env.preview()
    assert pr.space.level == space.AMBER and not pr.space.fits_now and pr.space.fits_after_review
    assert not pr.blocking
    # an unattended full run can't rely on review: it stops before writing
    assert env.run().status == history.ABORTED
    assert "new.bin" not in env.dst_files()


def test_review_delete_frees_space_then_write_succeeds(env, monkeypatch):
    _scenario(env)
    state = {"free": 2000}
    _tight_disk(monkeypatch, env, lambda: state["free"])
    sig = env.preview().plan.signature()
    clear = env.run(phase="clear", expected_summary=sig)
    assert clear.status in (history.OK, history.WARNINGS)
    # still too tight: write stage refuses
    out = env.run(phase="write", expected_summary=sig)
    assert out.status == history.ABORTED and "quarantined files" in out.message
    # user deletes the quarantined file at the review step
    store = QuarantineStore(env.conn, env.pair.id, DestWriter(env.dst, [env.src]))
    store.delete([i.id for i in store.items(run_id=clear.run_id)])
    state["free"] = 2000 + 8000
    out = env.run(phase="write", expected_summary=sig)
    assert out.status in (history.OK, history.WARNINGS), out.message
    assert "new.bin" in env.dst_files()


def test_red_when_even_clearing_quarantine_is_not_enough(env, monkeypatch):
    _scenario(env)
    env.s("huge.bin", b"H" * 30000)  # far more than quarantine (8000) could free
    _tight_disk(monkeypatch, env, lambda: 10)
    pr = env.preview()
    assert pr.space.level == space.RED and pr.blocking


def test_cli_phases(env, capsys):
    from filesync import cli

    _scenario(env)
    with env.source_unchanged():
        assert cli.main(["run", "music", "--phase", "clear"]) == 0
        assert "new.bin" not in env.dst_files()
        assert cli.main(["run", "music", "--phase", "write"]) == 0
    assert "new.bin" in env.dst_files()
