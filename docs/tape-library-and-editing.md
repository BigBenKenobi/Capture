# Tape library, editing and batch workflow (Milestone 4)

This page describes the modules behind tape management. They are plain Python
with no window code, so they are tested without a display; the app's screens
call them.

| Module | What it does |
|---|---|
| `capture.library.layout` | Where each file of a session lives, in the old flat layout or the new one |
| `capture.metadata.tape` | Tape details (`tape.json`) |
| `capture.library.index` | The library index: rescan, rebuild, search, sort, filter |
| `capture.library.actions` | Rename, find duplicates, safe removal, restore |
| `capture.library.thumbnails` | Thumbnail and contact sheet |
| `capture.editing.edl` / `editor` | Edit decision lists with undo and redo |
| `capture.editing.frames` | Real time of every frame and position of every audio sample |
| `capture.editing.export` | Lossless, verified export of programmes |
| `capture.editing.timeline` / `waveform` | Timecodes, zoom, stepping, audio overview |
| `capture.workflow.batch` | Tape queue, numbering, templates, parts, batch job planning |
| `capture.notifications` | Desktop notifications and optional sound |
| `capture.ui.edit_tab` | The Edit screen: timeline, marks, programmes, export |
| `capture.ui.queue_tab` | The Queue screen: a stack of tapes worked through in order |
| `capture.ui.library_tab` | The Library screen: search, sort, filter, tape details, safe removal |

## Session folder layout (version 2)

    Tape-001/
        master.mkv  tape.json  session.json  report.json  manifest.sha256  capture.log
        evidence/     source.framehash decoded.framehash packets.jsonl master-metadata.json ...
        edits/        programme-01.json ... bookmarks.json
        derivatives/  programme-01.mkv programme-01.export.json ...
        previews/     thumbnail.jpg contact-sheet.jpg waveform.json frame-index.json
        reports/      verification-history.json recovery-history.json conversion-history.json

Folders written before this layout (everything flat beside the master) are
read where they are. Nothing is moved: `SessionPaths.find(name)` looks in the
new place and then the old one, and `SessionPaths.new(name)` says where a new
file goes. Capture evidence of an old session stays flat so it is never split.

## Editing never touches the master

Edits are stored as one JSON file per programme in `edits/`. A programme is a
name, a title and one or more frame ranges of the master (`in` is the first
frame kept, `out` the first frame not kept). Removing a programme moves its
file to `edits/removed/`; it is not deleted.

Export decodes the master read-only and writes a new FFV1 + PCM Matroska file
to `derivatives/`. It refuses to replace an existing file and cannot be
pointed at a master.

### How cuts are made exact

* **Picture.** A master keeps the capture device's real timestamps, so frame
  *n* is not exactly *n*/25 s. The exporter reads the real time of every frame
  once (from `packets.jsonl` when that matches the master, otherwise from the
  master's packet list) and cuts between the real times of neighbouring frames.
* **Sound.** Matroska stores packet times in whole milliseconds, so cutting
  sound by timestamp can be up to 24 samples out. Sound is instead cut by
  sample number: each cut time is converted to one definite sample of the
  master, so programmes that share a cut point share no sample and lose none.
  Each sample keeps its own timestamp, so the master's audio-clock tracking
  survives in the export.
* **Joins.** When a section is cut out of the middle of a programme, picture
  and sound are joined separately so no silence is inserted. Sound and picture
  stay within a millisecond of their original alignment at each join.

### How every export is verified

An export is kept only if all of these hold; otherwise it is deleted and the
reason reported:

1. Every exported frame has the same SHA-256 (of the decoded picture) as the
   master frame it came from, read back by a separate seek.
2. The exported sound is byte-for-byte the master's samples for the span,
   sliced out independently in Python from a different seek point.
3. Sound starts where it did in the master relative to the first frame.
4. Size, pixel format, which field is shown first, aspect ratio, sample rate and channels
   are unchanged.
5. The export decodes end to end with CRC checking.
6. The master's size and modification time are unchanged.

`<name>.export.json` records the ranges, sample numbers, command and checks.

## The screens

**Edit.** Choose a recording; the first time, it is indexed in the background
(a long tape without packet evidence takes a few minutes, once). Click or
drag on the timeline to move, scroll to zoom, Left/Right to step one frame,
Shift+Left/Right one second. Mark in (I) and Mark out (O), then Add
programme; or add a bookmark (B) where each programme starts and use Split
tape at bookmarks. Undo with Ctrl+Z, save with Ctrl+S. Export writes verified
lossless copies to the recording's `derivatives` folder and never replaces an
existing file.

**Library.** Search covers labels, titles, people, places, tags and notes.
States shown and filtered are read through `capture.metadata.session`, the
same reader the rest of the app uses. Tape details are saved to `tape.json`.
Remove moves the folder to `.capture-trash` inside the library after the
folder name is typed; nothing is deleted. Rebuild index rereads every folder.

**Queue.** Add the tapes you are about to digitise (names, or a count for
Tape-001, Tape-002…) and any details shared by all of them. The first waiting
tape's name is put on the Record screen; after each recording the queue marks
it, writes its details, tape identity and part numbers into `tape.json`, and
fills in the next name. A tape that needs a second recording gets Add another
part. The queue is saved in the library folder and survives restarts.

Once tapes are recorded, **Back up recorded tapes…** copies every tape that
has no backup yet to a chosen drive, one at a time, and verifies each copy
(the same verified backup as the Library's Back up button). A tape that cannot
be backed up is marked with the reason and the others continue; running it
again retries only what is left. A backup stops if a recording starts.
**Make viewing copies** queues a copy of every recorded tape that has none on
the Convert screen, with the settings shown there and each recording's own
field order, and follows each copy to done or failed.

Notifications (never sent from offscreen test sessions, never waited for):

| When | Notification |
|---|---|
| Recording finished normally / did not finish normally | Recording finished / Recording interrupted (with the cause when known) |
| Checks passed / failed | Verification passed / Verification failed |
| The guard reports signal loss, no video frames or a blue no-signal screen, or the capture device is unplugged | Video signal lost, once when it begins; a dark or silent stretch alone is not announced |
| Disk space reaches warning, critical or stop level | Disk space is running low, once per level |
| Export or batch of viewing copies finished | Conversion finished |
| Batch backup finished / some tapes not backed up | Backup finished / Backup not finished |

`MainWindow.apply_notification_settings(raw)` switches to new preferences
while the app runs.

## Verification status

| Area | Status |
|---|---|
| Edit lists, undo/redo, timeline arithmetic | Automated, CLOUD: passed |
| Lossless export, frame and sample exactness, master unchanged | Automated, CLOUD (synthetic PAL-shaped FFV1 + PCM masters, including one with a late start, slow clock and offset sound): passed |
| Tape metadata, library index rebuild, duplicates, safe removal | Automated, CLOUD: passed |
| Batch workflow and notification logic | Automated, CLOUD: passed |
| Edit and Library screens, window wiring | Automated offscreen, CLOUD: passed |
| Edit and Library screens on the Fedora desktop (layout, picture stepping speed) | PENDING: LOCAL HARDWARE |
| Export from a real USB-Live2 capture | PENDING: LOCAL HARDWARE |
| Batch backup and batch viewing copies from the Queue screen | Automated offscreen, CLOUD: passed (backup with real files; one real viewing copy made by the Convert screen from a short generated master) |
| Signal-loss, low-disk, unplugged-device and interrupted notifications | Automated, CLOUD: passed with simulated health reports |
| Desktop notification and sound delivery on the Fedora desktop | PENDING: LOCAL HARDWARE |
| Signal-loss and unplugged-device notifications from the real USB-Live2 | PENDING: LOCAL HARDWARE |
| Batch backup to a real external drive | PENDING: LOCAL HARDWARE |
| Thumbnail and export speed on a multi-hour master | PENDING: LOCAL HARDWARE |
| Cutting real VHS material between programmes | PENDING: REAL VHS |

## Known limits

* Building the frame index for a session without usable `packets.jsonl` reads
  through the whole master once (no decoding). It is cached afterwards.
* Sound that begins before the first exported frame is not included; sound
  that runs past the last frame of the tape is.
* A viewing copy still being made when the app closes is shown as waiting in
  the Queue after a restart, even if the Convert screen goes on to finish it.
* Which conditions count as signal loss rests on the guard's thresholds, which
  are estimates until tuned on real USB-Live2 no-signal output.
