# Capture user guide

Capture records analogue video tapes into lossless preservation masters, proves that what
was saved is what was captured, and helps you keep, check, edit and share the results.

Read these in order the first time; each one is short.

| Guide | When to read it |
|---|---|
| [Quick start](quick-start.md) | Install Capture and make a first recording in ten minutes |
| [Connecting the hardware](hardware-connection.md) | Wiring a player to the USB-Live2 and the computer |
| [Supported hardware](supported-hardware.md) | What is supported, what has been tested, and how far |
| [Your first recording](first-recording.md) | Every control on the Record tab, and what happens when you stop |
| [Checking a recording](recording-verification.md) | What "passed" means, and what to do when a check does not pass |
| [Recovering an interrupted recording](recovery.md) | After a crash, a power cut or an unplugged device |
| [Calibrating for VHS](vhs-calibration.md) | Field order, end-of-tape detection and the quality timeline |
| [Audio synchronisation](audio-sync.md) | Measuring and correcting sound that is early, late or drifting |
| [Managing tapes](tape-management.md) | The Library, tape details, trimming and splitting a tape into programmes |
| [Restoration](restoration.md) | Cleaning up picture and sound without touching the master |
| [Making viewing copies](conversion.md) | Files for televisions, computers and phones |
| [Backing up](archival-backup.md) | Checksums, verified backup copies and restoring from them |
| [Troubleshooting](troubleshooting.md) | When something does not work |
| [Known limitations](known-limitations.md) | What Capture does not do yet, and what is still unproven |

For how Capture is built, see the developer documentation: [architecture](../architecture.md),
[packaging and releases](../packaging.md), [licensing](../licensing.md) and the engineering
notes beside them.

## The three kinds of file

Capture keeps these strictly apart.

| Kind | What it is | Capture's promise |
|---|---|---|
| **Preservation master** (`master.mkv`) | Exactly what the capture device delivered: lossless FFV1 video, uncompressed sound, original interlacing | Never modified, overwritten or deleted by Capture |
| **Restored copy** | The master with clean-up applied, kept at high quality | Made from the master; can always be remade differently |
| **Viewing copy** | A smaller file that televisions and phones play | Made from the master; can always be remade |

## How much has been proven

Capture is careful to say what kind of evidence stands behind each feature:

- **Automated**: tested on every change with generated picture and sound.
- **Hardware**: tested on the Fedora workstation with the USB-Live2 and a PlayStation 2.
- **Real VHS**: tested with a VHS player and real tapes. **Only just begun**: one five-minute
  recording so far.

The guides mark anything that still waits for hardware or real tapes. See
[Known limitations](known-limitations.md) for the full list.
