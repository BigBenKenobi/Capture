# Your first recording

## Before you start

- Run **Diagnostics > Check this computer…** once and fix anything marked "Needs fixing".
- Rewind the tape and, if you can, play a minute of it first to let the player settle.
- Close programs that use a lot of disk or processor. Recording always has priority inside
  Capture, but other programs can still slow the computer.

## The Record tab

| Control | What it does |
|---|---|
| Preview | The picture arriving from the device. It is a separate, lower-priority view: if it stutters, the recording is not affected |
| Sound meters | Left and right levels. Red at the top means the sound is clipping |
| **Tape name** | Names the recording's folder. Use what is written on the tape |
| **Save to** | The folder recordings go into. Each recording gets its own new folder; an existing one is never reused or overwritten |
| **Stop after** | Stop automatically after a set time. "Until I press Stop" records until you do; the other choices match common tape lengths |
| **End of tape** | "Monitor only" tells you when the picture has been blank for a long time. "Stop automatically" counts down and stops unless you press **Keep recording** or the picture returns |
| **Source** | The USB-Live2, or the test signal for trying things out |
| **Input** | Composite or S-Video |
| **Preview fields** | How the preview is deinterlaced. It changes the preview only; the master always keeps its original fields |

## While recording

The **Status** panel shows the elapsed time, the size of the master, free disk space and how
much recording time that leaves, frames recorded, missing frames, the frame rate and the
audio clock.

Warnings appear under the panel if disk space is running low or the signal looks lost
(blank picture, blue screen, silence, frozen picture). A warning about the signal is a
suspicion, not a verdict: a dark scene or a quiet passage can look the same. The recording
continues, and the event is saved so you can look at that moment later on the
[quality timeline](vhs-calibration.md).

Capture stops the computer from going to sleep while it is recording, also when a laptop's
lid is closed. You can lock the screen. If the system does not allow the lid part, Capture
says so when the recording starts: keep the lid open then. This has been tested in software
only; try closing the lid during a short test recording before trusting it with a tape.

If the disk is about to fill, Capture stops the recording safely while there is still room
to finish the file properly.

## Stopping

Press **Stop**, or let the timer or the end-of-tape detector stop it. Capture finishes the
file, then reads the entire master back in the background and compares it with what the
device delivered. For a long tape this takes several minutes. You can start the next tape
while it runs.

You cannot close Capture while it is recording; it asks you to stop and wait for the file to
be finished first. If you close it during a check, the check starts again the next time you
open Capture.

## The result

| You see | It means |
|---|---|
| Complete, checks passed | Every frame and every sound sample in the master matches what was captured, and the timing is consistent |
| Stopped early, checks passed | You stopped before the timer ended. The part that was recorded is intact |
| Checks failed | Something does not match. The master is kept. See [Checking a recording](recording-verification.md) |
| Interrupted | The recording did not end normally. See [Recovering an interrupted recording](recovery.md) |

"Passed" says the **file** is a faithful copy of what the device delivered. It does not say
the tape played well. Watch the result, and see [Calibrating for VHS](vhs-calibration.md)
for field order and [Audio synchronisation](audio-sync.md) for sound timing.

## Keyboard

| Keys | Action |
|---|---|
| Ctrl+R | Start recording. Stopping is deliberately left to the **Stop** button, so a stray key press cannot end a recording |
| F11 | Show the preview full screen. Esc, F11 or a double click returns |
| Ctrl+1, Ctrl+2, … | Switch to a tab |
| Ctrl+, | Open Settings |
| F1 | Open this guide |
| Ctrl+Q | Close Capture. Refused while a recording is running |

Every control can be reached with Tab and operated with Space or Enter.

## What is in the recording's folder

| File | What it is |
|---|---|
| `master.mkv` | The preservation master |
| `report.json`, `session.json` | The check results, and how the recording was made |
| `manifest.sha256` | Checksums for later integrity checks |
| `capture.log`, `source.framehash`, `packets.jsonl` and others | The evidence behind the checks. Keep them with the master |

## Next

Back it up ([Backing up](archival-backup.md)), then make a copy to watch
([Making viewing copies](conversion.md)).
