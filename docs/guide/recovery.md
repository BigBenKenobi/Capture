# Recovering an interrupted recording

A recording is **interrupted** when it did not end normally: the computer lost power,
Capture or FFmpeg crashed, the USB-Live2 was unplugged, or the disk filled or disappeared.

Capture writes the master in small pieces as it records, so nearly everything up to the
last half second normally survives.

## What Capture does

When Capture starts, it looks for recordings whose file was never finished. If it finds any,
the Record tab shows a **Recover** button saying how many.

**Recover** appears only when a recording was cut off before its file was finished, such as
by a crash or a power cut. An unplugged USB-Live2 is different: the file is finished properly
with everything recorded up to that moment, so the recording is kept, complete as far as it
goes and marked **Interrupted**, and there is nothing to recover and no Recover button.

Recovery:

1. **Never changes the interrupted master.** It is only read. Its size and date are compared
   before and after to prove it.
2. Copies everything that survived into a **new file**, `recovered.mkv`, in a new
   `recovery/attempt-001/` folder inside the recording's folder. Nothing is re-encoded.
3. Decodes the copy completely and compares it with the notes taken during recording.
4. Reports **how much survived** and what could not be verified.

Afterwards you can use the recovered copy like any other recording: **Play master** in the
Library opens it, and the Convert tab accepts the recording. Recovery needs room on the disk
for the copy, and says so before writing anything if there is not enough.

You can run recovery again; each attempt gets its own new folder and never replaces an
earlier one.

## What the result means

| State | Meaning |
|---|---|
| Recording: **Recovered** | The recording was interrupted and has been salvaged. This label is permanent |
| Integrity: **Inconclusive** | Everything that survived matches the recording notes, but nothing can show what the device delivered after the last saved moment |
| Integrity: **Failed** | Some of the surviving content does not match, or is damaged |

A recovered recording is never labelled as a clean, complete capture, because the end of it
is unknown. If you still have the tape, record it again and keep both.

## From a terminal

```
python3 -m capture.recovery ~/Videos/Capture             # list recordings and what is wrong
python3 -m capture.recovery ~/Videos/Capture --recover   # salvage those that need it
```

## Preventing interruptions

- Plug the USB-Live2 into the computer itself.
- Make sure there is enough disk space; Capture tells you before you start.
- Leave the computer on mains power. Capture prevents automatic sleep while recording (and
  sleep from closing a laptop's lid), but it cannot prevent a flat battery.

## Not yet proven on hardware

Recovery has been tested by deliberately killing recordings of generated signals. Unplugging
the USB-Live2 and pulling the video lead have been tried on the workstation, and the
recording was kept each time. The **Recover** button and a real power cut are still to be
tested there. See [Known limitations](known-limitations.md).
