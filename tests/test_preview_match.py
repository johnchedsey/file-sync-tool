"""The run must match the preview the user approved: the same files, not just the same totals (finding 11)."""

from __future__ import annotations

import os

from conftest import T0

from filesync import history


def test_same_counts_but_different_files_aborts(env):
    env.s("x.mp3", b"same")
    env.s("y.mp3", b"size")
    env.s("keep.mp3")
    env.run()
    os.remove(os.path.join(env.src, "x.mp3"))
    sig = env.preview().plan.signature()  # the user approves quarantining x.mp3

    # Before the run, x.mp3 is back and y.mp3 (same size) is gone instead.
    env.s("x.mp3", b"same", mtime=T0)
    os.remove(os.path.join(env.src, "y.mp3"))
    out = env.run(expected_summary=sig, only={"quarantine_deleted"})
    assert out.status == history.ABORTED and "changed since the preview" in out.message
    assert env.dst_files() == {"x.mp3", "y.mp3", "keep.mp3"}


def test_matching_preview_runs(env):
    env.s("x.mp3")
    env.s("keep.mp3")
    env.run()
    os.remove(os.path.join(env.src, "x.mp3"))
    sig = env.preview().plan.signature()
    assert env.run(expected_summary=sig).status == history.OK


def test_signature_without_digests_is_still_accepted(env):
    """A signature in the old [count, bytes] form (e.g. kept by an older version) still matches on totals."""
    env.s("x.mp3")
    env.s("keep.mp3")
    env.run()
    os.remove(os.path.join(env.src, "x.mp3"))
    sig = {k: v[:2] for k, v in env.preview().plan.signature().items()}
    assert env.run(expected_summary=sig).status == history.OK
