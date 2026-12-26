# Managing tapes

Three tabs look after a collection: **Library** (find, describe, check and back up
recordings), **Edit** (mark and export the programmes on a tape) and **Queue** (work
through a pile of tapes).

## The Library

The **Library** tab lists every recording in your capture folder with a thumbnail, its
date, length, size and states (see [Checking a recording](recording-verification.md)). A
recording whose details file is damaged or missing is still listed, with a warning.

Along the top:

- **Search** looks through labels, titles, people, places, tags and notes.
- **Filter**: all recordings, checks passed, checks failed, not checked yet, stopped early
  or interrupted, signal problems, not backed up, backed up, has exports or copies, has
  metadata problems.
- **Sort**: newest first, oldest first, name, date recorded, longest first, largest first.

| Button | What it does |
|---|---|
| **Play master** | Opens the recording in your video player |
| **Open folder** | Shows the recording's files |
| **Edit…** | Opens it on the Edit tab to mark, split and export programmes |
| **Convert…** | Sends it to the Convert tab |
| **Continue tape…** | Records the rest of an interrupted tape as a new part |
| **Rename…** | Changes the tape's label |
| **Remove…** | Moves the recording out of the library. Nothing is deleted |
| **Removed recordings…** | Puts a removed recording back, or deletes it for good |
| **Check files** | Re-reads the recording against its checksums |
| **Back up…** | Makes a verified backup copy ([Backing up](archival-backup.md)) |
| **Find duplicates** | Looks for the same tape recorded or copied twice |
| **Rebuild index** | Reads every recording folder again from scratch |
| **Refresh** | Looks for new and changed recordings |

The Library is built from the recording folders themselves. There is no separate database
to lose: if you move the capture folder to another computer, **Rebuild index** recreates
the list from what is there.

## Tape details

Select a recording to see and edit its details on the right, then press **Save details**:

tape label, title, date recorded (a year, a month or a day), approximate date ("summer
1994"), people, location, tags, tape format, tape condition, recording mode (SP, LP, EP),
playback deck, capture device, description and operator notes.

Details are stored in `tape.json` beside the master, never inside it, and suitable fields
are written into the copies you export.

## Trimming and splitting: the Edit tab

A tape often holds several programmes, with blank lead-in and noise at the end. Editing in
Capture is **non-destructive**: you mark the parts you want, and Capture remembers the marks
as small edit files in the recording's `edits/` folder. The master is only ever read.

Choose a recording at the top of the **Edit** tab. Move through it with the timeline, the
frame step buttons (or the Left and Right keys) and the marker buttons; **Zoom in**, **Zoom
out** and **Whole tape** change how much of the tape the timeline shows.

| Button | What it does |
|---|---|
| **Mark in (I)** / **Mark out (O)** | The programme starts and ends on these frames |
| **Add programme** | Makes a programme from the marked in and out points |
| **Set start** / **Set end** | Moves the selected programme's start or end to this frame |
| **Split here** | Splits the selected programme in two at this frame |
| **Cut out marked** | Removes the marked section from inside the selected programme |
| **Bookmark (B)** | Remembers this frame, with an optional note |
| **Chapter** | Starts a chapter of the selected programme here |
| **Split tape at bookmarks** | Makes one programme between each pair of bookmarks |
| **Rename…**, **Title…**, **Remove** | For the selected programme. Removing a programme never affects the recording |
| **Undo** (Ctrl+Z), **Redo** (Ctrl+Shift+Z) | Step back and forward through your edits |
| **Save edits** (Ctrl+S) | Saves the edit lists beside the recording. You can reopen and change them later |
| **Export selected**, **Export all** | Lossless copies of one programme or all of them |

Marks are exact to the frame, and sound is cut to the exact sample. An export is a **new**
lossless file (FFV1 video and PCM sound) in the recording's `derivatives/` folder. Capture
then checks every exported frame and sample against the same part of the master, and it
refuses to replace an existing file.

## Working through a pile of tapes: the Queue tab

- Type tape names separated by commas and press **Add**, or choose a number and press **Add
  numbered** for Tape-001, Tape-002 and so on.
- **Use for next recording** puts the selected tape's name on the Record tab. With **Fill in
  the next tape's name after each recording** ticked, Capture does this for you after each
  recording.
- **Move up**, **Move down**, **Rename…** and **Remove** arrange the queue. Removing a tape
  from the queue never affects recordings.
- **Add another part** is for a tape that continues in a second recording; the parts are
  kept together as one tape.
- Details you fill in under the queue are reused for each tape, so you type the deck, the
  format and the people once.
- **Clear finished** takes fully finished tapes off the list.

## Removing a recording

**Remove…** moves the recording out of the library after asking you to confirm. Nothing is
deleted, so it still uses its disk space.

**Removed recordings…** lists what you have removed. You can put a recording back, or delete
it for good after typing its name. That deletes the master and cannot be undone. It is the
only place in Capture that deletes a master, and Capture never does so on its own.

## Not yet proven

These screens are tested automatically with generated recordings. Editing and exporting a
real multi-hour USB-Live2 recording has not yet been timed or checked on the workstation.
