# Settings and first-run setup

## Settings

Settings are one file, `~/.config/capture/settings.json`, kept apart from both the program
and the recordings (`capture settings path` prints the exact location).

Guarantees (`capture.settings.store`, tested in `tests/unit/test_settings_store.py`):

- Opening settings never fails. No file means defaults. A damaged file is renamed to
  `settings.json.damaged-<date>` (never deleted) and defaults are used. One bad value falls
  back to its default without affecting the others.
- A value is checked when it is set, so nothing invalid is written. Values that only make
  sense together (the two disk-space warnings) are checked together.
- The file is written atomically: after a crash or power cut it is the complete old version
  or the complete new one.
- Settings saved by a newer Capture are kept when an older one saves the file.
- Only values changed from the defaults are stored, so improved defaults reach existing
  installations.

| Group | Settings |
|---|---|
| `folders` | Default capture folder, default backup folder |
| `devices` | Default capture device, audio device, video input, video standard (PAL) |
| `conversion` | Default conversion preset |
| `verification` | Check after recording (automatic, ask, postpone); days before the re-check reminder (0 = off) |
| `notifications` | Desktop notifications, sound, repeat interval, one switch per event |
| `disk` | Warning and urgent thresholds in minutes of recording left, finishing reserve |
| `background` | Jobs while idle, jobs while recording, processor load limit |
| `calibration` | Default calibration profile |
| `appearance` | Theme, keep the display awake while recording |
| `window` | Remember size and position; the saved size, position and layout |

From a terminal:

```
capture settings                       # show everything; * marks changed values
capture settings set disk.warning_minutes 45
capture settings export my-settings.json
capture settings import my-settings.json
capture settings reset disk            # one setting, one group, or everything
```

An export contains every setting except those tied to one computer's screen (window size and
position). Importing applies the valid values, reports any it could not accept, and never
changes the imported file.

In the app, the **Settings** button (or Ctrl+,) opens the Settings window. Nothing is saved
until **Save**; **Restore this page**, **Restore all defaults…**, **Import…** and **Export…**
are along the bottom.

Every setting on the screen changes what the app does:

- Folders, notifications, the disk-space thresholds and "keep the display awake" apply to
  each new recording. The default backup folder is where the backup dialogs start.
- The default device and audio device are used until a device is picked on the Record tab,
  and the default calibration profile until one is chosen on the Calibrate tab. What is
  picked there is remembered and wins. Defaults never change a recording that is running.
- The background limits govern the checks that run after a recording. Conversions have
  their own queue.
- "Check a recording when it finishes": automatic queues the check at once, ask offers the
  choice, postpone leaves the recording marked as not yet checked. A postponed check is
  never skipped silently: the recording stays "not yet checked" until
  **Diagnostics > Check recordings not yet checked** is used.
- The default restoration preset is loaded into the Convert tab when the app starts.
- Window size, position and tab are restored at start, and the theme applies at the next
  start.

## First-run setup

The first time Capture starts it shows the setup window, and **Diagnostics > Check this
computer…** shows it again at any time. The same checks run from a terminal:

`capture setup-check` answers "is this computer ready to record?" in plain language, and
says what to do about each thing that is not. It only looks; it changes nothing.

| Check | Result when it fails |
|---|---|
| Required programs (FFmpeg, ffprobe, v4l2-ctl, arecord, stdbuf) | Problem, with the `dnf install` line |
| FFmpeg version (7.1 or newer) | Problem; a build with no release number is checked by features instead |
| FFmpeg recording features (FFV1, PCM, Matroska and every option the recorder uses) | Problem, listing what is missing |
| Viewing-copy formats (H.264, H.265, AV1 encoders, conversion filters) | Never a problem: recording still works. Ready with x264/x265 or with OpenH264; a note when no H.264 encoder is found; explains `ffmpeg-free` and RPM Fusion |
| Video capture device found, and permission to use it | Pending when not plugged in; problem when not permitted, with the fix |
| Audio capture device found, and permission to use it | The same |
| Recording folder can be written to | Problem; proven by writing and removing a temporary file |
| Free disk space | Problem under one hour of recording, warning under a four-hour tape |
| Test recording (`--test-recording`) | Problem, keeping the test files for diagnosis |

The test recording uses the real recorder for ten seconds and lets it verify its own result.
With the USB-Live2 connected it records from the device; otherwise (or with `--no-hardware`)
it records a generated signal, which proves FFmpeg and the disk but **not** the hardware, and
says so. It records into a new folder of its own inside the recording folder and removes
that folder when it passes. It never touches an existing recording.

`--technical` adds the technical details, and `--json` prints everything for other tools.
The command exits with 1 only when something is a problem; a device that is simply not
plugged in is reported as pending.

### Verification status

| Part | Cloud (automated) | Fedora workstation with USB-Live2 |
|---|---|---|
| Every check outcome, against a simulated computer | Passed (`tests/unit/test_firstrun_checks.py`) | Not applicable |
| Checks on a real clean Fedora install | Passed in the Package workflow | PENDING on the real machine |
| Generated-signal test recording | Passed in CI and the Package workflow | PENDING |
| Device discovery and permission checks on real hardware | Cannot be tested | PENDING |
| Test recording from the USB-Live2 | Cannot be tested | PENDING |
