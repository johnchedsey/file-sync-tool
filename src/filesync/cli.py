"""Command line: filesync pair|preview|run|status|quarantine|schedule."""

from __future__ import annotations

import argparse
import contextlib
import csv
import os
import sys

from . import __version__
from . import config as config_mod
from . import db, engine, history, lock, safety
from .config import FolderPair
from .dest import DestWriter
from .planner import ACTION_CATEGORIES, quarantine_batches
from .quarantine import QuarantineStore
from .scheduler import DAYS
from .space import fmt_bytes

LABELS = {
    "new": "New files (copy)",
    "updated": "Updated files",
    "moved": "Moved / renamed",
    "quarantine_deleted": "To quarantine: deleted from source",
    "quarantine_replaced": "To quarantine: old versions",
    "attributes": "Attribute changes only",
    "unchanged": "Unchanged",
    "protected": "Kept (source unreadable)",
    "blocked": "Not copied (backup unreadable)",
}


def _print_preview(pr: engine.PreviewResult, details: bool) -> None:
    p = pr.pair
    print(f"\n=== {p.name}: {p.source} -> {p.backup}")
    if pr.error:
        print(f"  BLOCKED: {pr.error.message}")
        return
    assert pr.plan is not None
    s = pr.plan.summary()
    for key, label in LABELS.items():
        n, b = s["files"][key]
        print(f"  {label:<38}{n:>9}  {fmt_bytes(b):>10}")
    f = s["folders"]
    print(f"  {'Folders to create / remove / unchanged':<38}{f['create']:>5} / {f['remove']} / {f['unchanged']}")
    if s["skipped"]:
        print("  Skipped in source: " + ", ".join(f"{k}: {v}" for k, v in s["skipped"].items()))
    if pr.space:
        sp = pr.space
        print(
            f"  Disk space [{sp.level.upper()}] {sp.volume} ({sp.fs_name}): free {fmt_bytes(sp.free)}, "
            f"needed {fmt_bytes(sp.needed)}, after {fmt_bytes(sp.free_after)}"
        )
        for m in sp.messages:
            print(f"    - {m}")
    if pr.mass_delete:
        print(f"  NEEDS REVIEW: {pr.mass_delete}")
    if pr.mass_update:
        print(f"  NEEDS REVIEW: {pr.mass_update}")
    if pr.backup_created:
        print(f"  The backup folder {pr.pair.backup} doesn't exist yet. The sync creates it.")
    print(f"  NTFS last-access updates: {pr.last_access}")
    if details:
        for title, items in _detail_rows(pr.plan):
            if items:
                print(f"  -- {title}")
                for row in items:
                    print(f"     {row[0]}  ({fmt_bytes(row[1])})")


def _detail_rows(plan):
    return [
        ("New", [(c.entry.rel, c.entry.size) for c in plan.copies]),
        ("Updated", [(u.entry.rel, u.entry.size) for u in plan.updates]),
        ("Moved", [(f"{m.old.rel} -> {m.entry.rel}", m.entry.size) for m in plan.moves]),
        ("Quarantine (deleted from source)", [(q.old.rel, q.old.size) for q in plan.quarantines]),
        ("Attributes", [(a.entry.rel, 0) for a in plan.attrs]),
        ("Skipped (source unreadable)", [(f"{s.rel} [{s.reason}]", 0) for s in plan.skipped]),
        ("Not copied (backup location unreadable)", [(b.rel, b.size) for b in plan.blocked]),
    ]


def _write_csv(results: list[engine.PreviewResult], path: str, source_roots: list[str]) -> None:
    """Write the preview's file list. Raises SafetyError if ``path`` is inside a source."""
    safety.ensure_outside_sources(path, source_roots)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["pair", "action", "path", "size"])
        for pr in results:
            if pr.plan:
                for title, rows in _detail_rows(pr.plan):
                    for rel, size in rows:
                        w.writerow([pr.pair.name, title, rel, size])


def cmd_pair(args, cfg) -> int:
    if args.pair_cmd == "add":
        problem = config_mod.pair_name_problem(args.name)
        if problem:
            print(f"Refused name {args.name!r}: {problem}")
            return 2
        p = FolderPair(name=args.name, source=os.path.abspath(args.source), backup=os.path.abspath(args.backup),
                       extra_excludes=args.exclude or [], skip_hidden_system=args.skip_hidden, verify=args.verify)
        if any(x.name.lower() == p.name.lower() for x in cfg.pairs):
            print(f"A pair named {p.name!r} already exists.")
            return 2
        try:
            safety.check_pair_against_all(p, cfg.pairs)
        except safety.SafetyError as e:
            print(f"Refused: {e.message}")
            return 2
        config_mod.add_pair(p)
        print(f"Added pair {p.name!r}. Run `filesync preview {p.name}` to see what the first sync will do.")
    elif args.pair_cmd == "list":
        for p in cfg.pairs:
            print(f"{p.name:<20} {'on ' if p.enabled else 'off'}  {p.source}  ->  {p.backup}")
    elif args.pair_cmd == "remove":
        p = cfg.get(args.name)
        config_mod.remove_pair(p.id)
        print(f"Removed pair {p.name!r} (no files were touched).")
    return 0


def _pairs(cfg, name: str | None, all_: bool) -> list[FolderPair]:
    if all_:
        return [p for p in cfg.pairs if p.enabled]
    if not name:
        raise SystemExit("give a pair name or --all")
    return [cfg.get(name)]


def cmd_preview(args, cfg, conn) -> int:
    results = engine.preview_all(cfg, conn) if args.all else [engine.preview(cfg.get(args.name), cfg, conn)]
    for pr in results:
        _print_preview(pr, args.details)
    if args.csv:
        try:
            _write_csv(results, args.csv, cfg.source_roots())
        except safety.SafetyError as e:
            print(f"Refused: {e.message}")
            return 2
        print(f"\nDetails written to {args.csv}")
    return 1 if any(pr.blocking for pr in results) else 0


def cmd_run(args, cfg, conn) -> int:
    # The tray reports a scheduled sync once, when this lock is released.
    pairs = _pairs(cfg, args.name, args.all)
    with lock.scheduled_sync(len(pairs)) if args.trigger == "scheduled" else contextlib.nullcontext():
        return _run_pairs(pairs, args, cfg, conn)


def _run_pairs(pairs: list[FolderPair], args, cfg, conn) -> int:
    rc = 0
    for p in pairs:
        def progress(msg, done, total):
            if not args.quiet and (done % 200 == 0 or done == total):
                print(f"  [{done}/{total}] {msg}")
        only = {c.strip() for c in args.only.split(",") if c.strip()} if args.only else None
        if only is not None and not only <= set(ACTION_CATEGORIES):
            print(f"Unknown --only categories: {', '.join(sorted(only - set(ACTION_CATEGORIES)))}. "
                  f"Choose from: {', '.join(ACTION_CATEGORIES)}")
            return 2
        batch = expected = None
        if args.batch:
            pr = engine.preview(p, cfg, conn)
            if pr.plan is None:
                print(f"{p.name}: BLOCKED - {pr.error.message if pr.error else 'preview failed'}")
                rc = 1
                continue
            batches = quarantine_batches(pr.plan.quarantines, pr.quarantine_limit)
            batch = {q.old.rel for q in batches[0]} if batches else set()
            expected = pr.plan.signature()
            print(f"{p.name}: quarantine batch 1 of {max(len(batches), 1)} ({len(batch):,} of {len(pr.plan.quarantines):,} files)")
        out = engine.run(p, cfg, conn, trigger=args.trigger, allow_mass_delete=args.confirm_mass_delete,
                         allow_mass_update=args.confirm_mass_update,
                         only=only, quarantine_rels=batch, expected_summary=expected, phase=args.phase,
                         progress=progress)
        print(f"{p.name}: {out.status.upper()} - {out.message}")
        if out.result:
            d = out.result.done
            print(f"  copied {d['copied']}, updated {d['updated']}, moved {d['moved']}, quarantined {d['quarantined']}, "
                  f"attributes {d['attributes']}, {fmt_bytes(d['bytes_copied'])} written")
            for rel, why in out.result.skipped[:20]:
                print(f"  skipped: {rel} ({why})")
            for rel, err in out.result.failed[:20]:
                print(f"  FAILED: {rel}: {err}")
        if out.status not in (history.OK, history.WARNINGS):
            rc = 1
    return rc


def cmd_status(args, cfg, conn) -> int:
    history.reconcile_interrupted(conn)
    for p in cfg.pairs:
        last = history.last_run(conn, p.id)
        held = QuarantineStore(conn, p.id, DestWriter(p.backup, cfg.source_roots())).held_totals()
        when = f"{last.started} {last.status} - {last.message}" if last else "never run"
        print(f"{p.name:<20} last: {when}")
        print(f"{'':<20} quarantine: {held[0]} files awaiting review ({fmt_bytes(held[1])})")
    return 0


def cmd_quarantine(args, cfg, conn) -> int:
    p = cfg.get(args.name)
    store = QuarantineStore(conn, p.id, DestWriter(p.backup, cfg.source_roots()))
    if args.q_cmd == "list":
        items = store.items(reason=args.reason, run_id=args.run)
        for i in items:
            print(f"{i.id:>6}  {i.quarantined_at}  run {i.run_id}  {i.reason:<26} {fmt_bytes(i.size):>10}  {i.original_rel}")
        n, b = store.held_totals()
        print(f"{n} files held, {fmt_bytes(b)}")
        return 0
    ids = _select_ids(store, args)
    if not ids:
        print("Nothing selected.")
        return 0
    if args.q_cmd == "delete":
        size = sum(i.size for i in store.items() if i.id in set(ids))
        if not args.yes:
            ans = input(f"Permanently delete {len(ids)} files ({fmt_bytes(size)}) from quarantine? Type DELETE to confirm: ")
            if ans.strip() != "DELETE":
                print("Cancelled.")
                return 1
        res = store.delete(ids)
        print(f"Deleted {res.count} files ({fmt_bytes(res.bytes)}).")
        if res.failures:
            print()
            print(f"{len(res.failures)} files could not be deleted and are still in quarantine:")
            for f in res.failures:
                print(f"  {f.path}")
                print(f"      {f.reason}")
            print()
            print("To look into it, open the folder in Explorer, for example:")
            print(f'  explorer /select,"{res.failures[0].path}"')
            return 1
    elif args.q_cmd == "export":
        res = store.export(ids, args.to, cfg.source_roots())
        print(f"Copied {len(res.written)} files to {args.to}")
        if res.failures:
            print()
            print(f"{len(res.failures)} files could not be copied:")
            for f in res.failures:
                print(f"  {f.item.original_rel}")
                print(f"      {f.reason}")
        if res.not_held:
            print(f"Not in quarantine: {', '.join(map(str, res.not_held))}")
        if res.failures or res.not_held:
            return 1
    return 0


def _select_ids(store: QuarantineStore, args) -> list[int]:
    if args.ids:
        return [int(x) for x in args.ids.split(",") if x.strip()]
    if args.all_held or args.run is not None or args.reason:
        return [i.id for i in store.items(reason=args.reason, run_id=args.run)]
    return []


def cmd_schedule(args, cfg) -> int:
    from . import scheduler

    s = cfg.settings.schedule
    if args.s_cmd == "set":
        s.kind, s.time, s.day, s.enabled = args.kind, args.time, args.day, True
        scheduler.install(s)
        config_mod.update_settings(schedule=s)
        print(f"Scheduled {s.kind} at {s.time}" + (f" on {s.day}" if s.kind == "weekly" else ""))
    elif args.s_cmd == "remove":
        scheduler.remove()
        s.enabled = False
        config_mod.update_settings(schedule=s)
        print("Schedule removed.")
    else:
        print(scheduler.query() or "No schedule installed.")
    return 0


def _hh_mm(text: str) -> str:
    """argparse type for a 24-hour time: "2:05" -> "02:05"."""
    try:
        hh, mm = (int(x) for x in text.split(":"))
        if 0 <= hh < 24 and 0 <= mm < 60 and len(text.split(":")[1]) == 2:
            return f"{hh:02d}:{mm:02d}"
    except ValueError:
        pass
    raise argparse.ArgumentTypeError(f"{text!r} isn't a time like 02:00 (24-hour HH:MM)")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="filesync", description="Echo-style backup with quarantine. Never modifies the source.")
    ap.add_argument("--version", action="version", version=f"FileSync {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    pp = sub.add_parser("pair", help="manage folder pairs")
    ps = pp.add_subparsers(dest="pair_cmd", required=True)
    a = ps.add_parser("add")
    a.add_argument("name")
    a.add_argument("source")
    a.add_argument("backup")
    a.add_argument("--exclude", action="append", help="extra exclude pattern (repeatable)")
    a.add_argument("--skip-hidden", action="store_true", help="skip hidden/system files in the source")
    a.add_argument("--verify", action="store_true", help="compare file contents by hash (slow)")
    ps.add_parser("list")
    r = ps.add_parser("remove")
    r.add_argument("name")

    pv = sub.add_parser("preview", help="dry run: show what a sync would do")
    pv.add_argument("name", nargs="?")
    pv.add_argument("--all", action="store_true")
    pv.add_argument("--details", action="store_true", help="list every file")
    pv.add_argument("--csv", help="write the full list to a CSV file")

    rn = sub.add_parser("run", help="sync now")
    rn.add_argument("name", nargs="?")
    rn.add_argument("--all", action="store_true")
    rn.add_argument("--confirm-mass-delete", action="store_true", help="allow a run that quarantines more than the threshold")
    rn.add_argument("--confirm-mass-update", action="store_true",
                    help="allow a run that replaces more backup files with new versions than the threshold")
    rn.add_argument("--only", help="comma-separated change categories to apply, e.g. new,moved "
                                    "(new, updated, moved, quarantine_deleted, attributes, folders_create, folders_remove)")
    rn.add_argument("--phase", default="all", choices=["all", "clear", "write"],
                    help="clear = stage 1 only (quarantine, moves, folder removal); write = stage 2 only "
                         "(updates, new files). Review/delete quarantine in between to free space.")
    rn.add_argument("--batch", action="store_true",
                    help="quarantine only the next batch of deleted files (within the per-run limit); "
                         "check it with `preview --details` first")
    rn.add_argument("--trigger", default="manual", choices=["manual", "scheduled", "gui"])
    rn.add_argument("--quiet", action="store_true")

    sub.add_parser("status", help="last run and quarantine size for each pair")

    q = sub.add_parser("quarantine", help="review quarantined files")
    qs = q.add_subparsers(dest="q_cmd", required=True)
    for name in ("list", "delete", "export"):
        x = qs.add_parser(name)
        x.add_argument("name")
        x.add_argument("--reason")
        x.add_argument("--run", type=int)
        if name != "list":
            x.add_argument("--ids", help="comma-separated item ids")
            x.add_argument("--all-held", action="store_true", help="select every held item (with filters)")
        if name == "delete":
            x.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
        if name == "export":
            x.add_argument("--to", required=True, help="folder to copy files into (must not be inside a source)")

    sc = sub.add_parser("schedule", help="Windows Task Scheduler integration")
    scs = sc.add_subparsers(dest="s_cmd", required=True)
    st = scs.add_parser("set")
    st.add_argument("kind", choices=["daily", "weekly"])
    st.add_argument("time", type=_hh_mm, help="HH:MM (24h)")
    st.add_argument("--day", default="SUN", type=str.upper, choices=list(DAYS), help="MON..SUN for weekly")
    scs.add_parser("remove")
    scs.add_parser("show")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cfg = config_mod.load()
    except config_mod.ConfigError as e:
        print(e)
        return 2
    try:
        if args.cmd == "pair":
            return cmd_pair(args, cfg)
        if args.cmd == "schedule":
            return cmd_schedule(args, cfg)
        conn = db.connect()
        try:
            return {"preview": cmd_preview, "run": cmd_run, "status": cmd_status, "quarantine": cmd_quarantine}[args.cmd](args, cfg, conn)
        finally:
            conn.close()
    except config_mod.PairNotFound as e:
        print(e)
        return 2
    except config_mod.ConfigError as e:  # config.json broke while this command ran
        print(e)
        return 2


if __name__ == "__main__":
    sys.exit(main())
