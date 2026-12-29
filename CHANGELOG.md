# Changelog

All notable changes to FileSync are listed here, newest first.

Versions follow [Semantic Versioning](https://semver.org/): **MAJOR.MINOR.PATCH**. While the version is 0.x:
- **MINOR** (0.**x**.0) means new features or changed behaviour.
- **PATCH** (0.x.**y**) means bug fixes only.
- **1.0.0** will mark the first release considered stable.

Each version is tagged in git as `vX.Y.Z`. See "Releasing" in [CLAUDE.md](CLAUDE.md).

## [Unreleased]

### Changed
- **A scheduled sync, and Sync all, show one notification when they end**, instead of one for every folder pair. It says how many pairs are backed up, adds up what was copied, updated, moved and quarantined, and names the pairs that had problems, worst first. If the sync ended before reaching every pair, it says how many didn't run. If you cancel or quit during **Sync all**, it says how many pairs were synced. A sync of a single pair still shows that pair's own result.

### Fixed
- The tray didn't show a notification for the very first sync after installing, or for a sync that ended after another one that had started later.
- Removing a folder pair whose last sync had failed left the tray icon red until enough other syncs had run.

## [0.8.0] - 2026-12-24

### Fixed
- FileSync could crash as it closed if you had used **Preview all**. This happened after any sync had finished. Closed previews also no longer stay in memory.

### Changed
- **Preview all shows at a glance which folder pairs have changes.** A line at the top says how many pairs were checked and how many have changes, are blocked or have files that can't be read, and the folder pair list shows each pair's number of changes. The window opens on the first pair with changes; before, it always opened on the first pair, so it could look as if only that one had been checked.

## [0.7.0] - 2026-12-24

### Added
- **All folder pairs in the Quarantine tab.** Choose **All folder pairs** at the top of the folder pair list to see every pair's quarantined files together, with a column showing which pair each file belongs to. Filtering, preview, **Copy out to…** and permanent delete work across pairs, and the delete confirmation names the pairs involved. The tab still opens on a single pair.

### Fixed
- Permanently deleting quarantined files while the backup drive was unplugged removed them from the quarantine list as if they had been deleted, although they were still on the drive. They now stay in the list, and FileSync says the drive isn't connected.
- In the Quarantine tab, switching to another folder pair or refreshing could leave files selected that you hadn't picked, ready to be deleted. The selection is now cleared.
- **Copy out to…** and `filesync quarantine export` left out files they couldn't read without saying so, and stopped at the first other error. They now copy the rest and report what wasn't copied and why; the command returns exit code 1 in that case.

## [0.6.1] - 2026-12-20

### Fixed
- The FileSync window and tray app no longer crash when `config.json` is damaged. At startup, a message says the settings file can't be read, offers **Show file**, and FileSync closes without changing the file. Before, it crashed, and when started at sign-in it simply never appeared. If the file gets damaged while FileSync is open, buttons and menus show the same message, and the tray icon turns red with one notification until the file is fixed.

## [0.6.0] - 2026-12-20

### Added
- **A sync stops for review when it would replace many backup files.** Many files changing at once is what ransomware looks like, and so is a program that rewrites every file (a tag editor, a photo app writing metadata). If a sync would replace more backup files with new versions than the per-run limit, scheduled, command-line and "Sync now" runs stop with **needs review**, the same way they do for too many deleted files. The limit is the larger of 500 files or 5% of the backup, and never more than half of it. You can change it under **Settings › Safety**. To go ahead, tick "I have reviewed…" in the preview, or run `filesync run <pair> --confirm-mass-update`. Old versions still go to quarantine as before.

### Changed
- Pair names can't contain `< > : " / \ | ? *` or control characters, and can't end with a dot or a space, because the name is used in log file names. Existing pairs with such names keep working and can still be edited.
- `filesync schedule set` now checks the time (24-hour `HH:MM`) and `--day` (MON to SUN) before it installs the task.
- A scheduled sync may now run for up to 72 hours (before: 12), so the first full backup of a large library isn't stopped part-way.

### Fixed
- If listing the top level of the source folder failed part-way (for example, a USB drive dropping out for a moment), backup files the listing hadn't reached went to quarantine as if they had been deleted. The sync now stops with "Could not scan" and changes nothing.
- If a folder or file in the backup couldn't be read, the matching source files were copied over the backup copies without quarantining them first. They are now left alone and listed as **Not copied: backup location unreadable** in the preview, in `filesync preview` and in the run's warning.
- A pair name containing characters such as `?`, `*` or `:` made every sync of that pair fail, and the run stayed "running" in History.
- A sync that was killed part-way (power loss, the scheduled task's time limit, Windows shutting down) stayed "running" in History and in the tray forever. These runs are now shown as aborted, with "Interrupted (FileSync was closed or the PC shut down before the run finished)".
- Saving settings could undo changes that another FileSync process had just made. `filesync run --all` could drop a pair added in the window while it ran. Editing or removing a pair in the window could forget the drive identity that a scheduled sync had just recorded, which weakened the drive check until the next sync. Each change now saves only what it changes, and two FileSync processes saving at the same time no longer interfere.
- A sync approved in a preview could still go ahead if a different set of files had changed, as long as the counts and total sizes were the same. It now stops with "Files changed since the preview".
- If an updated file's new version couldn't be put in place, the backup was left with no file at that path and the old version in quarantine. The old version is now put back.
- Cancelling or pausing a sync left `_SyncTrash\manifest.json` out of date.
- If FileSync crashed just after moving a file into quarantine, the file could stay in `_SyncTrash` with no record, so it never appeared for review. The next sync now records it.
- Automatic purging of old quarantine (if turned on) no longer runs after a cancelled or paused sync, or between the two steps of a staged sync.
- `filesync` now gives a clear message for a damaged `config.json` and leaves the file as it is. Before, it showed a traceback. Unexpected internal errors are no longer reported as "no folder pair named…".
- Opening a source file could leak a Windows file handle if the last step of opening it failed.

### Internal
- The test that checks which modules may write files now reads the code's structure rather than searching text. It also catches `open(..., "w")`, `pathlib`, `os.open`, Win32 file functions and shell commands, and it checks that each user-chosen export checks its target folder first.

## [0.5.0] - 2026-11-27

### Changed
- The write step's run message now reads `Writes completed: x New, x Updated, xx.x GB Written`.
- On the Folder pairs tab, a run that finished with warnings shows only `Warning: <reason>` in the Status column (in amber). The full message is in the cell's tooltip and on the History tab.

## [0.4.0] - 2026-11-27

### Added
- **The PC no longer goes to sleep by itself during a sync.** This applies to scheduled, CLI and GUI syncs. The display can still turn off, and closing the lid or choosing Sleep still puts the PC to sleep. While a sync is paused, or between the stages of a staged sync, the PC can sleep as usual.
- You can now change the **source and backup folders** of a pair that has already synced, in **Edit folder pair**. Before anything is saved, FileSync checks the new folders and explains what the change means:
  - A backup folder that holds this pair's marker file (for example the same drive under a new letter) is recognised as the same backup, so the quarantine and run history carry over.
  - A different backup folder starts a new backup: the first sync copies everything. Files still held in quarantine in the old backup stay in its `_SyncTrash` and are no longer listed; the confirmation says how many.
  - A new source on a different drive becomes the drive FileSync expects from now on.
  - Nothing is copied, moved or deleted when you save. FileSync offers a preview of the next sync straight away, and a paused sync of that pair is dropped.
- **Preview** works for a new pair, or a pair moved to a new backup, whose backup folder doesn't exist yet. The preview plans it as an empty backup and says the sync will create the folder; previewing still creates nothing. A pair that has synced before still stops with "Backup folder not found" if its folder is missing, and so does any pair whose backup drive isn't connected.

### Fixed
- **Browse…** in **Edit folder pair** did nothing for a pair that had already synced.
- If **Edit folder pair** refused a change (for example a backup inside a source) and you then pressed Cancel, the refused name and folders stayed in memory and could be saved later.
- A pair's backup folder may no longer be the same as, or nested inside, another pair's backup. Each pair's sync would quarantine the other pair's files.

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
