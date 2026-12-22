# Managing tapes

## The Library

The **Library** tab lists every recording in your capture folder, newest first, with its
date, size and states (see [Checking a recording](recording-verification.md)). A recording
whose details file is damaged or missing is still listed, with a warning, rather than
hidden.

| Button | What it does |
|---|---|
| **Play master** | Opens the master in your video player |
| **Open folder** | Shows the recording's folder |
| **Convert…** | Sends the recording to the Convert tab |
| **Check files** | Re-reads the recording against its checksums |
| **Back up…** | Makes a verified backup copy |
| **Refresh** | Looks at the capture folder again |

The Library is built from the recording folders themselves. There is no separate database
to lose: if you move the capture folder to another computer, Capture rebuilds the list from
what is there.

## Tape details

Each recording can carry details about the tape: a label, title, recording date (exact or
approximate), people, place, description, tape format and condition, the player used, your
notes and tags. They are stored in `tape.json` beside the master, never inside it, and
suitable fields are written into the copies you export.

## Trimming and splitting without touching the master

A tape often holds several programmes, with blank lead-in and noise at the end. Capture's
editing is **non-destructive**: you mark the parts you want, and Capture remembers the marks
as small "edit decision" files in the recording's `edits/` folder. The master is only ever
read.

- A **programme** is a name and one or more ranges of frames from the master.
- Marks are exact to the frame, and sound is cut to the exact sample.
- Changes can be undone and redone, and edits can be reopened and changed later.
- Removing a programme moves its edit file to `edits/removed/`; it is not deleted.

Exporting a programme writes a **new** lossless file (FFV1 video and PCM sound) into the
recording's `derivatives/` folder. Capture then proves that every exported frame and sample
is identical to the same part of the master. It refuses to replace an existing file.

## Working through a pile of tapes

Capture can queue tape names in advance, number tapes automatically, reuse details between
tapes, and let you start the next tape while the last one is still being checked. Long
tapes that are recorded in several parts are kept together as parts of one tape.

## Removing a recording

Capture never deletes a master silently. Removal is a deliberate, confirmed step, and a
removed recording is moved aside so it can be restored, not erased.

## Status of the screens

The Library list and its buttons above are in the app now. The screens for editing tape
details, marking programmes on a timeline, and the tape queue are being finished; the
features behind them are complete and tested, and this guide will be updated with the exact
buttons when the screens are released. See [Known limitations](known-limitations.md).
