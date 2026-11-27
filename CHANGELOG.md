# Changelog

All notable changes to FileSync are listed here, newest first.

Versions follow [Semantic Versioning](https://semver.org/): **MAJOR.MINOR.PATCH**. While the version is 0.x:
- **MINOR** (0.**x**.0) means new features or changed behaviour.
- **PATCH** (0.x.**y**) means bug fixes only.
- **1.0.0** will mark the first release considered stable.

Each version is tagged in git as `vX.Y.Z`. See "Releasing" in [CLAUDE.md](CLAUDE.md).

## [Unreleased]

## [0.3.0] - 2026-11-27

### Added
- **Pause and resume** a running sync. A **Pause** button next to Cancel stops the sync after the current file and turns into **Resume**. While paused, no file is open or half-written.
  - If FileSync closes while a sync is running or paused (tray **Quit**, closing the window when there's no tray icon, or Windows signing out), the sync stops after the current file and is saved as paused. The run is recorded with the new status `paused`.
  - The next time FileSync opens, it shows the paused sync with **Resume** and **Discard** buttons, and a tray notification.
  - A plain "Sync now" or "Sync all" picks up where it stopped. A sync you approved in a preview resumes by opening a fresh preview with the same choices preselected, because files may have changed while FileSync was closed.
  - A paused sync is dropped automatically once another run finishes that pair, for example the nightly scheduled task.
- The preview has a **Quarantine list** view showing every file that will go to quarantine: files deleted from the source and old versions of updated files. It's the default view whenever anything will be quarantined.
- An **All changes** view lists every file in the order the sync handles it.
- The preview's file list has **Step** and **Action** columns, for example "Move to quarantine", "Copy to backup", "Replace with newer version". Quarantine actions are highlighted.
- FileSync remembers the size and position of the main window, the preview and the review window, along with column widths and divider positions, between sessions. They're stored in `gui.ini` in the app-data folder.
- Every table column can now be resized by dragging. Before, path and message columns stretched to fill the window and couldn't be dragged; now the last column fills the leftover width.

### Changed
- "I have reviewed the quarantine list" shows how many files the list contains, and stays disabled until the list has been shown.
- The CSV export includes the step and action for each file.

### Fixed
- The preview's file list silently stopped at 20,000 rows. It now says how many are shown and points to the filter or CSV export.
- If some quarantined files can't be permanently deleted (in use by another program, access denied, drive disconnected), the rest are still deleted. A window lists each failed file with the reason, and has **Show in folder** and **Open quarantine folder** buttons to look into it in Explorer. The failed files stay in quarantine and stay selected, ready to delete again. Before, one such file stopped the delete with no message, and files already deleted could still show as held. `filesync quarantine delete` lists the failures and exits with code 1.
- The Quarantine column on the Folder pairs tab didn't update after deleting quarantined files until the next sync. It now updates right away, and whenever you switch back to the tab.

## [0.2.0] - 2026-11-26

### Added
- **Step-by-step sync** from the preview: 1. quarantine (also moves and empty-folder removal; no new data written) → 2. **review and delete** quarantined files to free space → 3. write new and updated files.
  - The review window shows the files just quarantined and a live free-space check.
  - **Continue** stays disabled until there's room; **Stop here** ends the sync without writing anything.
- Disk-space level **amber** when the sync fits only after deleting reviewed quarantine. **Red** now means it won't fit even then.
- `filesync run --phase clear|write` to do the same steps by hand on the command line.
- Version numbers: shown in the window title, tray tooltip and Settings tab; `filesync --version`; each run's history entry and log records the version that ran it.
- Database schema versioning with automatic upgrades. Existing history is kept.

### Changed
- All quarantine, moves and folder removal now finish before any data is written.
- Run messages say what each step did (`Quarantine step done: …`, `Write step done: …`) and always give the reason for a warning, for example low space below the reserve.

### Fixed
- The write step of a fully approved sync was labelled "Partial sync", and low-space warnings showed "0 items skipped".
- A backup folder the account can't write to (permissions from another PC) showed "Unexpected error". It now stops with an explanation and an `icacls` hint.

## [0.1.0] - 2026-11-26

First version.

### Added
- Echo-style sync: new and changed files are copied; renames and moves are detected and moved within the backup.
- **Quarantine instead of delete:** removed and replaced files go to a hidden `_SyncTrash` on the backup drive. You review, copy out or permanently delete them in the Quarantine tab.
- **Source protection:** source files are opened read-only at the Windows level, every write is checked to stay inside the backup (including through junctions), and nothing is ever written to a source drive.
- Unreadable source items (in use, access denied, cloud-only, encrypted) are skipped and their backup copies kept.
- **Safety stops:** missing or empty source, drive identity changes, mass removal over the per-run limit, not enough disk space, overlapping folders.
- **Preview** with counts and sizes for each kind of change, per-file lists, CSV export and a disk-space check.
- Approving changes by category (click rows), and **quarantine batches** within the per-run limit.
- Command line, Windows Task Scheduler integration, and a desktop app with a system tray icon.
