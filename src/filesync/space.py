"""Destination disk-space estimate and file-system limit warnings."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field

from . import winfs
from .config import GB, Settings
from .planner import Plan

GREEN, AMBER, RED = "green", "amber", "red"
FAT32_MAX = 4 * GB - 1
MAX_PATH = 260


@dataclass
class SpaceNeed:
    dst_root: str
    needed: int
    largest: int
    big_files: list[str] = field(default_factory=list)  # 4 GB or larger (FAT32 problem)
    long_paths: list[str] = field(default_factory=list)


@dataclass
class SpaceReport:
    level: str
    volume: str
    fs_name: str
    total: int
    free: int
    needed: int
    peak: int
    free_after: int
    reserve: int
    quarantine_bytes: int
    messages: list[str] = field(default_factory=list)
    reclaimable: int = 0  # bytes that permanently deleting quarantined files could free

    @property
    def blocking(self) -> bool:
        """Can't go ahead even after reviewing quarantine (or a file-system limit is hit)."""
        return self.level == RED

    @property
    def fits_now(self) -> bool:
        return self.peak <= self.free

    @property
    def fits_after_review(self) -> bool:
        return self.peak <= self.free + self.reclaimable


def need_for(plan: Plan, dst_root: str) -> SpaceNeed:
    """Bytes the plan adds to the backup drive.

    Quarantines and moves are renames on the same drive, so they free nothing.
    Old versions of updated files stay in quarantine, so updates add their
    full new size.
    """
    sizes = [(c.entry.rel, c.entry.size) for c in plan.copies] + [(u.entry.rel, u.entry.size) for u in plan.updates]
    needed = sum(s for _, s in sizes)
    largest = max((s for _, s in sizes), default=0)
    root_len = len(winfs.plain_path(os.path.abspath(dst_root)).rstrip("\\")) + 1
    long_paths = [r for r, _ in sizes if root_len + len(r) >= MAX_PATH]
    long_paths += [m.entry.rel for m in plan.moves if root_len + len(m.entry.rel) >= MAX_PATH]
    big = [r for r, s in sizes if s > FAT32_MAX]
    return SpaceNeed(dst_root, needed, largest, big, long_paths)


def fmt_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def check(needs: list[SpaceNeed], settings: Settings, quarantine_bytes: int = 0, reclaimable: int | None = None) -> SpaceReport:
    """Check one or more pairs' needs against the destination drive they share.

    ``reclaimable`` is the space that permanently deleting quarantined files would
    free: what's already in quarantine plus what this sync will quarantine. If the
    sync only fits after that, the level is AMBER, not RED. The GUI's review step
    can free the space, and the write stage re-checks before copying anything.
    """
    if reclaimable is None:
        reclaimable = quarantine_bytes
    assert needs, "need at least one SpaceNeed"
    root = needs[0].dst_root
    vol = winfs.volume_info(root)
    fs_name = vol.fs_name if vol else ""
    usage = shutil.disk_usage(_existing_ancestor(root))
    needed = sum(n.needed for n in needs)
    peak = needed + max(n.largest for n in needs)
    free_after = usage.free - needed
    reserve = int(max(usage.total * settings.reserve_percent / 100, settings.reserve_min_gb * GB))
    msgs: list[str] = []
    level = GREEN
    if peak > usage.free and peak <= usage.free + reclaimable:
        level = AMBER
        msgs.append(
            f"Not enough free space yet: the sync needs {fmt_bytes(peak)} but only {fmt_bytes(usage.free)} is free. "
            f"Permanently deleting at least {fmt_bytes(peak - usage.free)} of quarantined files at the review step "
            "will make room before new files are written."
        )
    elif peak > usage.free:
        level = RED
        msgs.append(
            f"Not enough space: the sync needs {fmt_bytes(peak)} (including temporary space) but only "
            f"{fmt_bytes(usage.free)} is free. Short by {fmt_bytes(peak - usage.free)}, even after clearing quarantine."
        )
    elif free_after < reserve:
        level = AMBER
        msgs.append(
            f"Low space: only {fmt_bytes(free_after)} would be left after this sync, below the reserve of {fmt_bytes(reserve)}."
        )
    big = [f for n in needs for f in n.big_files]
    if fs_name.upper() in ("FAT32", "FAT") and big:
        level = RED
        msgs.append(f"The destination is {fs_name}, which can't store files of 4 GB or more ({len(big)} files): " + ", ".join(big[:5]))
    long_paths = [f for n in needs for f in n.long_paths]
    if long_paths:
        if level == GREEN:
            level = AMBER
        msgs.append(
            f"{len(long_paths)} paths will be longer than 260 characters on the backup. FileSync handles them, "
            "but some programs may not open them."
        )
    if quarantine_bytes:
        msgs.append(f"Quarantine currently holds {fmt_bytes(quarantine_bytes)} on this drive; reviewing it could free that space.")
    return SpaceReport(
        level, vol.mount_point if vol else root, fs_name, usage.total, usage.free, needed, peak, free_after,
        reserve, quarantine_bytes, msgs, reclaimable,
    )


def _existing_ancestor(path: str) -> str:
    p = os.path.abspath(path)
    while not os.path.exists(p):
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    return p
