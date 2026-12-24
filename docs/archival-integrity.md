# Archival integrity and capture provenance

Plan sections 2.9 and 2.10. The command-line recorder (`capture record`) and
the app window both call them through `capture.recording.preservation`:
provenance is saved before recording starts and completed after the
post-capture check, and the master is checksummed after that check whatever
its verdict. None of these steps can stop or fail a recording; a problem is
shown as a warning.

In the app, the Library shows each recording's archive state and has two
buttons. **Check files** compares the selected recording with its checksums
(for a recording made before checksums existed it creates them first, and says
so). **Back up…** copies it to a folder you choose and verifies the copy. Both
run in the background, refuse to start during a recording and stop themselves
if one starts, because recording has priority.

## Two separate checks

| Check | Question it answers | Where |
|---|---|---|
| Capture content audit (existing) | Does the master hold exactly what the device delivered? | `source.framehash` vs `decoded.framehash` |
| Archival checksum (this module) | Has a stored file changed since it was checksummed? | `manifest.sha256` |

Neither replaces the other, and their results are stored separately.

## Checksums: `capture.archive`

`manifest.sha256` sits in the session folder and uses the standard format, so
it can also be checked without Capture: `sha256sum --check manifest.sha256`.

It lists the files that must never change after recording: `master*.mkv` and
the evidence written during capture (`source.framehash`, `packets.jsonl`,
`audio-clock.txt`, `capture.log`, in the session root or under `evidence/`).
Files the app rewrites later (`tape.json`, `report.json`, `decoded.framehash`,
edits, derivatives) are left out so that a mismatch always means modification
or corruption.

A checksum is never recalculated. Running `checksum` again only adds files that
are not listed yet, such as a later recording part. A file that changes while
it is being read is refused, so a master still being written cannot be
checksummed by accident.

    capture archive checksum SESSION...
    capture archive verify SESSION... [--older-than DAYS]
    capture archive verify SESSION... --backup BACKUP_DIR
    capture archive backup SESSION... --to BACKUP_DIR [--repair]
    capture archive status SESSION...

`--library DIR` acts on every session in a recordings folder. Exit status is 0
when everything passed, 1 when an integrity problem was found and 2 when the
operation could not be carried out.

## Verified backup

`backup` copies a session to `BACKUP_DIR/<session name>`:

1. The backup folder must already exist. A missing folder usually means an
   unplugged drive, and creating it would put the "backup" on the same disk.
2. Free space is checked before anything is written.
3. Each file is written under a temporary name, flushed, read back from the
   storage (not from memory) and compared before it takes its final name.
4. The source is checked against its manifest in the same read. A source file
   that no longer matches is never copied and the backup stops.
5. Existing backup files are never overwritten by a failed copy. A backup file
   found damaged is reported and left alone; `--repair` replaces it and keeps
   the damaged file beside it as `<name>.damaged-<time>`.
6. A different recording already stored under the same name is refused.

Running the backup again resumes it: intact files are checked, not recopied.
`derivatives/` and `previews/` are skipped unless `--include-derivatives` is
given, because they can be regenerated from the master.

Restoring is the same operation in the other direction:
`capture archive backup BACKUP_DIR/Tape-001 --to RECORDINGS_DIR`.

## History and archive state

Every checksum, check and backup is appended to
`reports/verification-history.json` with its date, result and per-file detail.
Events carry `"mechanism": "archival-checksum"`; events from other mechanisms
in the same file are preserved. The session and its backup exchange events, so
each holds the full history. A damaged history file is renamed aside, never
deleted.

After a backup or a backup check, the command line stores the archive state in
`session.json` (and refreshes the backup's copy of that file).

`archive_state(session)` reports `local_only`, `backup_pending`, `verified` or
`verification_failed`. `backed_up` (copied but unverified) is never produced,
because every copy is verified as it is written.

`capture.archive.reminder.due_sessions(sessions, days)` lists the recordings whose own files
last passed a check more than `days` ago (counted from when the checksums were made if never
checked since). The Library's reminder row (`capture.ui.recheck_reminder`) shows them and
checks them all through `ArchiveActions.start_check_many`; the setting is
`verification.recheck_days`. `verification_due(session, days)` and `verify --older-than DAYS`
support periodic checks from a terminal; `verify --backup` re-reads a backup against the original's
manifest without trusting the manifest stored on the backup.

## Provenance: `capture.provenance`

`provenance.json` records application, Python and PySide6 versions; FFmpeg
version, build configuration and library versions; operating system and
kernel; the video device (node, stable paths, USB vendor/product/serial,
driver and module version, `v4l2-ctl` identity); the ALSA card; video and
audio inputs, standard, resolution, pixel format, frame rate and sample rate
(read from the actual command, not assumed); the full command; start and end
times; warnings; verification results; and the calibration profile.

    record = begin_provenance(command, video_device=..., audio_device=..., calibration_profile=...)
    write_provenance(session, record)                  # at start, so a crash still leaves it
    write_provenance(session, finish_provenance(record, warnings=..., verification=...))

Unknown values are stored as `null`, never guessed. For sessions recorded
before this existed, `reconstruct_provenance(session)` builds a record marked
`"origin": "reconstructed"` from that session's own files; versions those
sessions did not save stay `null`.

## Verification status

| Item | Environment | Status |
|---|---|---|
| Checksums, verify, history, backup, restore, failure handling | CLOUD | Passed (`tests/unit/test_archive.py`) |
| Provenance collection with simulated sysfs/procfs, reconstruction | CLOUD | Passed (`tests/unit/test_provenance.py`) |
| Backup to a real external drive, including unplugging mid-copy | LOCAL HARDWARE | Pending |
| Provenance from the real USB-Live2 (USB identity, driver, ALSA card) | LOCAL HARDWARE | Pending |
| Command-line recorder saves provenance and checksums on a generated-signal capture | CLOUD | `tests/integration/test_capture_preservation.py` (runs in CI) |
| App window saves provenance and checksums; Library check and backup buttons | CLOUD | `tests/gui/test_archive_actions.py` (runs in CI) |
| Check and backup buttons on the Fedora desktop with a real drive | LOCAL HARDWARE | Pending |
