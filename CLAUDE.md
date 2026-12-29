# FileSync

A Windows backup tool similar to SyncToy's "Echo" mode. It keeps a backup folder in sync with a source folder (music and photo libraries) on a schedule. It is written in Python 3.14, with a PySide6 GUI and system tray app, and runs automatically through Windows Task Scheduler.

## Non-negotiable rules

1. **The source is never modified.** No writes, renames, deletes, timestamp or attribute changes, and no marker, lock or state files on the source drive.
   - Only `src/filesync/source.py` may receive source paths, and it exposes read-only operations only (`scan()`, and `open_read()` which opens files with `'rb'`).
   - Never pass a source path to any function that writes.
   - Source drive identity uses the volume serial number, stored in config, never a file on the source.
   - `open_read()` opens files with `CreateFileW(GENERIC_READ)`, sharing read, write and delete, so the OS refuses writes through the handle and other programs are never blocked. Keep it that way. Plain `open()` also loses the Windows error code, so "in use" can't be told apart from "access denied".
2. **All writes go through `src/filesync/dest.py` (DestWriter).** Every operation resolves the real target path (following junctions and symlinks) and must fail if the target is outside the backup root or inside the source root. Never call `os.remove`, `shutil.move`, `os.replace` or similar directly anywhere else. The only exceptions are FileSync's own state in the app-data folder (`appdata.py`, `db.py`, `history.py`, `lock.py`, `scheduler.py`'s task XML, and `gui/ui_state.py`'s `gui.ini` window layout). `tests/test_safety.py::test_no_module_outside_dest_and_appdata_calls_write_apis` enforces this with an AST check (os/shutil writes, `open()` for writing, `pathlib`, `os.open`, Win32 file functions, shell commands). User-chosen output paths (CSV export, quarantine "copy out") must go through a DestWriter, or call `safety.ensure_outside_sources` in the same function that opens the file (the test checks the CSV exports for this).
3. **Nothing is ever hard-deleted from the backup during a sync.** Deleted and replaced backup files go to `<backup>\_SyncTrash\<YYYY-MM-DD>\...` and are recorded in the quarantine manifest. A source file whose place in the backup couldn't be read (a backup folder that failed to list, a cloud-only or linked item) is never copied over it: the planner reports it in `Plan.blocked`. Permanent deletion happens only through the Quarantine review (GUI or `filesync quarantine delete`) after the user confirms. Auto-purge is opt-in and off by default.
4. **Preview has no side effects.** Planning and previewing must not write to either side.
5. **An unreadable source item is never treated as deleted.** A file or folder that is locked, access-denied, cloud-only or encrypted is reported as skipped, and its backup copy (or the whole backup subtree) is left untouched. If listing the source (or backup) **root** fails part-way, the scan raises and the run aborts with `scan_failed`.
6. **Safety guards abort the run rather than guess.** These are: source missing or empty; drive identity mismatch; mass quarantine over the threshold (more than the larger of 500 files or 5%); mass replace over the threshold (updates: more than the larger of 500 files or 5%, `allow_mass_update` / `--confirm-mass-update`); not enough disk space; source and backup paths that overlap or nest. Both "mass" limits are capped at half the backup.

## Layout

- `src/filesync/` — the engine. It has no Qt imports, so it can run headless from Task Scheduler.
  - `config.py`: folder pairs, stored in `%APPDATA%\FileSync\config.json`. `appdata.py` locates the app-data folder (`FILESYNC_HOME` overrides it; the tests use this).
    Change the config with `update_pair(pair_id, **fields)`, `add_pair`, `remove_pair`, `update_settings` or `editing()`: they reload `config.json` and save it under `lock.config_lock`, so changes made meanwhile by another process are kept. `save(cfg)` replaces everything; don't use it to save a config loaded earlier. A damaged file raises `ConfigError` and is never overwritten.
  - `engine.py`: `preview()`, `preview_all()` (which adds up disk space for pairs on the same drive) and `run()`. The CLI, the scheduled task and the GUI all go through these.
    `check_folder_change()` (read-only) and `apply_folder_change()` handle editing a synced pair's folders: a backup with the pair's marker keeps the pair ID; any other backup gets a new pair ID and `backup_id = None`, so the next run initialises it. A new source re-records the volume serial.
  - `winfs.py`: ctypes helpers for long paths, attributes, volume info and resolved-path comparisons.
  - `source.py`, `dest.py`: the read-only source gateway and the guarded backup writer.
  - `scanner.py`, `planner.py`, `executor.py`: scan both sides, compare them into a plan (Copy, Update, Move, Quarantine, Attributes), and carry out the plan.
  - `quarantine.py`: the quarantine manifest (SQLite, mirrored to `_SyncTrash\manifest.json`), with delete-selected and "copy out" to a folder outside every source. `add()` writes the row as `pending` before moving the file and marks it `held` after; `reconcile_pending()` (run by `engine.run` under the pair lock) settles rows left by a crash. `undo_add()` only rolls back an update whose new version couldn't be put in place. There is no "restore to backup": the next echo run would quarantine the file again, and FileSync never restores into a source.
  - `space.py`: destination disk-space estimate and warnings.
  - `safety.py`, `lock.py`, `history.py`: pre-run checks, per-pair locks, and run history (SQLite in `%APPDATA%\FileSync`).
    `engine.run` takes the pair lock **before** creating the run row and releases it after finishing it, so a `running` row with a free lock belongs to a process that died. `history.reconcile_interrupted()` (tray poll, main window refresh, `filesync status`) marks those rows aborted. `lock.scheduled_sync()` is held by `cli.cmd_run` for a whole `--trigger scheduled` run, across all pairs. The tray (`Tray._notify_finished`) collects the finished scheduled runs while it is held and shows one summary (`sync_summary`) once it is free. The lock file records how many pairs the sync set out to run, so pairs it never reached are reported. It only informs and never stops a sync. "Sync all" gets the same summary without the lock: it runs in the tray's own process, so `Tray._busy` keeps the window's job until it ends. Log file names are sanitised (`history.log_file_name`); new pair names are checked with `config.pair_name_problem`.
  - `scheduler.py`: creates and removes the Windows scheduled task via `schtasks.exe`.
  - `power.py`: `keep_awake()` (wrapped around the body of `engine.run`) stops Windows idle sleep during a run via `SetThreadExecutionState`; the request is per thread. `allow_sleep()` lifts it while a GUI job is paused (`worker.Job.report`).
  - `cli.py`: `filesync preview|run|status|quarantine|schedule`.
- `src/filesync/gui/` — the PySide6 app: main window, preview dialog, quarantine view, history and tray. The engine runs in a `QThread` worker.
  A damaged `config.json` (`ConfigError`): `app.main` checks it before building any window and closes with `common.show_config_error`; `app.install_error_hook` shows the same message for handlers that hit it later; `Tray.poll` handles it itself (red icon, one notification). Never rewrite the file.
- `tests/` — the pytest suite. `test_gui_smoke.py` runs Qt offscreen. To render screenshots offscreen, set `QT_QPA_FONTDIR=C:\Windows\Fonts`, otherwise text draws as boxes.

## Granular approval

`engine.run(..., only={...})` applies only the chosen categories from `planner.ACTION_CATEGORIES`, using `Plan.restricted()`. In the GUI, the preview window's summary rows are the approval controls (multi-select, and clicking a row toggles it). With no rows selected, the "I have reviewed the quarantine list" box approves everything. On the CLI, use `filesync run <pair> --only new,moved`.

Rules:
- "updated" always includes quarantining the old versions.
- The mass-removal stop only applies when `quarantine_deleted` is approved, and the mass-replace stop only when `updated` is approved. In the GUI, the "reviewed" box approves both; the preview's `run_requested` signal carries both flags, and `SyncSession.allow_update` takes the update approval on to the write step.
- The space check uses only the approved changes.
- The full plan must still match the preview (`expected_summary`). `Plan.signature()` is `[count, bytes, digest]` per category; the digest identifies which files. `planner.signature_matches` compares totals only for an old `[count, bytes]` signature.

**Quarantine batches:** `safety.quarantine_limit()` is the per-run limit: the larger of the count setting and the percentage setting, capped at half the backup. When deleted-from-source files exceed it, `planner.quarantine_batches()` splits them into batches no larger than the limit, in path order, keeping each folder in one batch where possible. `engine.run(quarantine_rels=...)` runs one batch, and needs no confirmation as long as that batch is within the limit.

Batches are interactive only. In the GUI, the preview runs again after each batch so the next one can be reviewed. On the CLI, use `run --only quarantine_deleted --batch`. Scheduled runs never batch automatically: they still stop with `needs_review`. Otherwise a drive that is unplugged or only partly connected would get its backup emptied a batch at a time.

## Run order inside `executor.execute`

Remove stale `.filesync-tmp` files → **stage 1, "clear"**: quarantine files deleted from the source → moves → remove folders → **stage 2, "write"**: updates → create folders → copy new files → attribute updates.

Stage 1 writes no new data, so all of it finishes before anything is copied. For an update, the new copy is **staged first**. The old version is quarantined only after the source has been read successfully, so a locked source file never costs you the backup copy. That's why updates belong to stage 2. If the commit then fails, the old version is moved back (`QuarantineStore.undo_add`). `store.flush_manifest()` runs in a `finally`, so a cancel or pause still updates `manifest.json`. Auto-purge runs only after a run that wasn't cancelled, and only for `phase` `all` or `write`.

## Staged sync (GUI)

Preview → **Sync** → `engine.run(phase="clear")` → `ReviewDialog` (the files just quarantined, a live free-space check, delete some or all) → `engine.run(phase="write")`.
- `planner.CLEAR_CATEGORIES` and `WRITE_CATEGORIES` define the two stages. The flow lives in `MainWindow._begin_sync` and `_after_clear`.
- The review window appears when stage 1 quarantined something, or when stage 2 doesn't fit in the current free space.
- **Continue** stays disabled until the stage-2 write fits. **Stop here** ends the session; nothing is written.
- With quarantine batches, stage 2 is deferred until after the last batch. After each batch's review, the preview reopens for the next batch.
- The space check distinguishes **amber** (fits once reviewed quarantine is deleted: `SpaceReport.fits_after_review`) from **red** (doesn't fit even then). Any run that writes data requires `fits_now`. Space is never assumed to be freed during a run.
- `expected_summary` is `Plan.signature()`. Only the **file** categories in the current stage are compared, because folder counts legitimately shift between stages.
- "Sync now", "Sync all", scheduled and CLI runs use `phase="all"`: both stages back to back, no pause, nothing deleted. On the CLI, `run --phase clear|write` lets you review in between by hand.

## Pause and resume (GUI)

- `Job.report` (the progress callback) waits there while the job is paused. The executor's `tick()` calls it before each change, so a pause always falls between files, with nothing open or half-written. Pausing holds the pair lock, so a scheduled run of that pair is refused until the job resumes or stops.
- `engine.StopSignal.stop(pausing=True)` ends a run with status `history.PAUSED` instead of `ABORTED`. The GUI does this when it quits mid-sync (`MainWindow.request_quit` for tray Quit, `shutdown` on `aboutToQuit`).
- `gui/paused_job.py` saves what to resume in `paused_job.json` in the app-data folder. A `sync` job ("Sync now"/"Sync all") resumes by running again directly. A `staged` job (approved in a preview) resumes through a **fresh preview** with the same categories preselected, because the run must still match what the user reviewed.
- The record is dropped on **Discard**, or by `still_needed()` once every pair in it has a later OK or warnings run.

## Sync semantics

- New in source → copy. Size differs, or modified time differs by more than 2 seconds (FAT/exFAT tolerance) → update. The old backup version is quarantined first. Only attributes differ → attribute update, no recopy.
- In the backup but not in the source → first try rename/move detection (same size and modified time, plus a partial hash) and move the file within the backup. Otherwise quarantine it.
- Copies are written to a `.tmp` file, then `os.replace` puts them in place, and modified times are preserved.
- Excluded: `_SyncTrash`, `.filesync-id`, `Thumbs.db`, `desktop.ini`, `$RECYCLE.BIN`, `System Volume Information`, `*.tmp`, `~$*`. Reparse points (junctions and symlinks) in the source are skipped.
- Paths use the `\\?\` prefix to support long paths.

## Commands

```powershell
python -m venv .venv; .venv\Scripts\Activate.ps1
pip install -e ".[dev]"
pytest                                # full test suite
filesync preview <pair>               # dry run with counts, sizes and space check
filesync run <pair> | --all
filesync-gui                          # GUI and tray app (--minimized for startup)
schtasks /Query /TN FileSync\Nightly /V
```

## Versioning and releasing

- **Semantic Versioning.** While on 0.x, bump MINOR for features or behaviour changes and PATCH for fixes only. 1.0.0 is the first release considered stable.
- **One source of truth:** `src/filesync/__init__.py` `__version__`. `pyproject.toml` reads it (`dynamic = ["version"]`); never hard-code the version anywhere else.
- **`CHANGELOG.md`:** record changes under `## [Unreleased]` as you go. `tests/test_versioning.py` fails if the newest released heading doesn't match `__version__`.
- The version is shown in the window title, tray tooltip, Settings tab and `filesync --version`, and is stored per run (`runs.app_version`, plus the first line of each run log).
- **Database schema:** `db.SCHEMA_VERSION` is kept in `PRAGMA user_version`. To change the schema: update `SCHEMA` (for new databases), add `MIGRATIONS[n]` (upgrades n → n+1 for existing databases), bump `SCHEMA_VERSION`, and add an upgrade test. A database newer than the app is refused rather than modified.

**To release X.Y.Z:**
1. Set `__version__ = "X.Y.Z"`.
2. In `CHANGELOG.md`, rename `## [Unreleased]` to `## [X.Y.Z] - YYYY-MM-DD` and add a fresh empty `## [Unreleased]` above it.
3. Run `pytest`, then `pip install -e .` so the installed metadata matches.
4. Commit as "Release X.Y.Z" and merge into `main`.
5. On `main`, tag the release (`git tag -a vX.Y.Z -m "FileSync X.Y.Z"`), then push it (`git push origin main vX.Y.Z`). Only tag or push when the user asks.
6. Create the GitHub release from that version's changelog section. The notes are the section body, without its `## [X.Y.Z]` heading. Write them to a temp file (a scratch file, not inside the repo), then run:
   `gh release create vX.Y.Z --verify-tag --title "FileSync X.Y.Z" --notes-file <notes.md> --latest`
   Check with `gh release list`; the new release should be marked **Latest**. Releases are published to GitHub, so only create them when the user asks.

## Development process

Work test-first, then review before committing.

1. **Test first.** Use the `tdd` skill for any change in behaviour: see a test fail, make it pass, then tidy up.
2. **Review.** Run `/tdd-review` before committing or merging a change in behaviour. Blocking findings are fixed first. After a second review the user decides what is left; there is no third.
3. **Test gate.** `.claude/hooks/test_gate.py` runs the suite whenever Claude is about to finish, and sends Claude back if it fails. If Claude stops again without changing the code, it lets it stop and warns you. It skips code that already passed with the same packages. When Claude ends in a worktree, it tests both that and the project the session started in. It needs `.venv` (a worktree uses the main checkout's), and `python` on the PATH. `tests/test_tdd_gate.py` covers it.

## Testing rules

- Every engine test uses the source-snapshot fixture: paths, sizes, modified times, attributes and SHA-256 are recorded before the test and asserted unchanged afterwards. Do not add engine tests without it.
- Use `tmp_path` folders only. Never point tests at real drives (F:, H:, K:, M:, V: hold real data).
- Mock `shutil.disk_usage` for disk-space tests.
- When testing manually against real libraries, run `preview` first and review it before `run`.
