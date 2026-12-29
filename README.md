# FileSync

FileSync keeps a backup drive in step with your main drive, like SyncToy's **Echo** mode, but with extra safety for irreplaceable photos and music.

- **New and changed files** are copied to the backup. **Renamed and moved files** are moved within the backup instead of being copied again.
- **Files deleted from the source are not deleted from the backup.** They go to a hidden `_SyncTrash` folder on the backup drive. You review them in the **Quarantine** tab and delete them yourself when you're sure. Choose **All folder pairs** there to see every pair's files in one list.
- **FileSync never changes the source.** Source files are opened read-only, and every write is checked to make sure it lands inside the backup folder.
- **Preview** shows exactly what a sync will do: counts and sizes for each kind of change, the full file lists, and a check that the backup drive has enough space.
- If a source file is in use or can't be read, it is **skipped** and its backup copy is kept.
- Runs automatically through **Windows Task Scheduler**. A **tray icon** shows the status and pops up a notification after each sync (one summary for a whole scheduled sync or **Sync all**).

## Setup

```powershell
cd c:\projects\file-sync-tool
python -m venv .venv
.venv\Scripts\pip install -e ".[gui,dev]"
.venv\Scripts\filesync-gui
```

1. **Folder pairs → Add…** Choose your main folder (e.g. `F:\Music`) and a backup folder (e.g. `K:\Backup\Music`).
2. Click **Preview** and check the counts and the disk-space panel. Click rows to approve only some kinds of change, or tick the review box to approve everything, then click **Sync**. The sync runs in three steps:
   1. **Quarantine:** files deleted from your source move to quarantine, and renamed or moved files are moved within the backup. No new data is written yet.
   2. **Review and delete:** a window lists the files just quarantined and shows free space against what step 3 needs. Permanently delete the ones you're sure about to make room, or keep them for later.
   3. **Write:** new and updated files are copied.
   If there are more quarantined files than the per-run limit, they come in batches, and new files are written after the last batch.
3. **Schedule & settings**: choose a daily or weekly time, click **Install / update schedule**, and tick **Start the FileSync tray icon when I sign in**.

## Command line

```powershell
filesync pair add Music F:\Music K:\Backup\Music
filesync preview Music --details          # or: filesync preview --all --csv C:\temp\plan.csv
filesync run --all
filesync run Music --phase clear          # step 1 only; review/delete quarantine, then:
filesync run Music --phase write          # step 3
filesync status
filesync quarantine list Music
filesync quarantine export Music --ids 12,13 --to C:\Recovered
filesync quarantine delete Music --all-held
filesync schedule set daily 02:00
```

## Safety stops

A sync stops without changing anything if any of these happen:

- The source folder is missing or empty (for example, the drive isn't connected).
- A drive has changed. The source drive is checked by its volume serial number and the backup by its `.filesync-id` marker, so a reshuffle of drive letters is caught.
- More files would be quarantined than your threshold allows. The default is the larger of 500 files or 5% of the backup. Review the preview and confirm to go ahead.
- The backup drive doesn't have enough free space to write new files. The preview shows amber when deleting quarantined files at the review step would make enough room, and red when even that wouldn't be enough.
- The source and backup folders overlap in any way.

The app's settings, history and logs are stored in `%APPDATA%\FileSync`.
