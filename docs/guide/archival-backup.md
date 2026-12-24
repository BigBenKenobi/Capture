# Backing up

A recording that exists on one drive is one failure away from being lost. Capture makes
backup copies that are **checked as they are written**, and can re-check both the original
and the copy at any later time.

## Make a verified backup

1. Connect the backup drive and make sure the folder you want to use **already exists** on
   it. Capture will not create the backup folder itself: a missing folder usually means the
   drive is not connected, and creating it would quietly put the "backup" on the same disk
   as the original.
2. In the **Library**, select the recording and press **Back up…**, then choose the folder.

Capture then:

- checks there is enough free space before writing anything;
- copies each file, reads it back **from the drive** and compares it before the copy counts;
- checks the original against its own checksums at the same time, and stops rather than
  copy a file that no longer matches;
- never overwrites an existing backup file with a failed copy.

Running the same backup again resumes it. Files already copied are checked, not copied
again. Viewing copies and thumbnails are skipped, because they can be remade from the
master.

Set your usual backup folder once in **Settings > Folders**.

From a terminal:

```
capture archive backup ~/Videos/Capture/TAPE-FOLDER --to /run/media/you/Backup/Tapes
capture archive backup --library ~/Videos/Capture --to /run/media/you/Backup/Tapes
```

## Check a recording or its backup later

- **Check files** in the Library re-reads a recording against its checksums.
- When a recording has not been checked for 180 days, the Library shows a reminder with a
  **Check them now** button that checks every recording that is due, one after another.
  Change the number of days, or turn the reminder off with 0, in **Settings > Checking
  recordings**. A desktop notification about it is sent at most once a week.
- `capture archive verify TAPE-FOLDER --backup /path/to/backup` re-reads the backup against
  the original's checksums.
- `capture archive verify --library ~/Videos/Capture --older-than 180` checks everything not
  checked in the last 180 days.
- `capture archive status TAPE-FOLDER` shows the history.

Every checksum, check and backup is recorded with its date and result in the recording's
`reports/verification-history.json`, and the same history is kept with the backup.

The Library shows the archive state of each recording:

| State | Meaning |
|---|---|
| Local only | No backup has been made |
| Backup pending | A backup was started and has not finished |
| Verified | A backup exists and matched when last checked |
| Verification failed | The recording or its backup did not match its checksums |

## If a backup file is found damaged

Capture reports it and leaves it alone. To replace it from a good original:

```
capture archive backup TAPE-FOLDER --to BACKUP-FOLDER --repair
```

The damaged file is kept beside the new one, renamed with `.damaged-` and the time, so
nothing is destroyed.

## Restore from a backup

Restoring is the same operation in the other direction, with the same checks:

```
capture archive backup /run/media/you/Backup/Tapes/TAPE-FOLDER --to ~/Videos/Capture
```

## Good practice

- Keep the backup on a **different physical drive**, and ideally a second one somewhere
  else.
- Back up soon after recording, before editing or converting.
- Re-check stored recordings a couple of times a year.
- Keep the whole recording folder together. The evidence files beside the master are what
  let anyone prove, later, that the master is intact.

## Not yet proven on hardware

Backup and restore are tested automatically, including full disks, read-only drives and
damaged copies. A backup of a real multi-hour recording to an external drive on the
workstation is still to be timed and confirmed.
