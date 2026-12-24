# Checking a recording

Capture keeps several separate judgements about each recording, because they answer
different questions. The Library shows them side by side.

| State | Question | Values |
|---|---|---|
| **Recording** | How did the recording end? | Recording, Complete, Stopped early, Interrupted, Recovered |
| **Integrity** | Is the master a faithful copy of what the device delivered? | Pending, Checking, Passed, Failed, Inconclusive |
| **Signal quality** | Did the incoming signal look healthy? | Unknown, Clean, Warnings, Severe problems |
| **Physical sync** | Has the sound timing been measured against the picture? | Unverified, Verified, Correction required |
| **Archive** | Is there a verified backup? | Local only, Backup pending, Verified, Verification failed |

They are independent. A recording you stopped early can pass its integrity check and still
says "Stopped early". A recovered recording keeps "Recovered" for ever.

## What the integrity check does

While recording, Capture notes a fingerprint of every video frame and every block of sound
as it arrives from the device, together with its timestamp. After the recording stops,
Capture decodes the whole finished master and compares:

- **Content**: every frame and every sound block must be identical to what arrived.
- **Timing**: every timestamp must match, so picture and sound keep the relationship they
  had at the device.
- **Completeness**: both picture and sound must run right up to the moment you stopped.
- **The audio clock**: the sound in the master must follow the device's own clock closely.
- **The capture log**: no reported overruns, corruption or timestamp errors.

"Passed" means all of these held. The check is automatic and cannot be skipped for a
finished recording.

## What it does not tell you

- Whether the **tape** played well. Tracking noise, dropouts and a worn tape are recorded
  faithfully.
- Whether the **field order** is right for deinterlacing. See
  [Calibrating for VHS](vhs-calibration.md).
- Whether sound and picture are in **sync as the camera saw them**. The check proves the
  master matches the device; it cannot know about delays inside the player. See
  [Audio synchronisation](audio-sync.md).

## A second, separate check: archival checksums

When a recording finishes, Capture also writes `manifest.sha256`, a list of SHA-256
checksums for the master and its evidence files. This answers a different question: **has a
stored file changed since then?**

In the **Library**, select a recording and press **Check files** to re-read it against its
checksums. Do this now and then for recordings you keep for years; drives fail quietly.
Capture reminds you: once a recording has gone 180 days without a check, the Library shows
a reminder with a **Check them now** button. The number of days is in **Settings > Checking
recordings**; 0 turns the reminder off. A recording whose last check failed is not part of
the reminder, because it is already shown as failed.
From a terminal:

```
capture archive verify ~/Videos/Capture/TAPE-FOLDER
capture archive verify --library ~/Videos/Capture --older-than 180
```

The checksum file uses the standard format, so it can also be checked without Capture:
`sha256sum --check manifest.sha256`.

## When a check does not pass

| Result | What to do |
|---|---|
| **Failed**, content or timing differs | Keep the files. Use **Copy technical details** and look at the errors listed. Record the tape again if you can, and compare |
| **Failed**, picture or sound ended early | The device stopped delivering before you pressed Stop. Check the cables and USB port, then record again |
| **Inconclusive** | Capture could not finish the comparison, for example after an interruption. See [Recovering an interrupted recording](recovery.md) |
| **Check files** reports a mismatch | The stored file has changed or the drive is failing. Do not overwrite your backup. Restore from the backup instead ([Backing up](archival-backup.md)) |

Capture never deletes or repairs a master because a check failed.

## Reporting a problem

**Diagnostics > Export diagnostic report…** saves a zip with versions, logs and the selected
recording's reports (not the video itself). **Copy technical details** copies a shorter
summary to the clipboard.
