# Recording reliability (Milestone 2)

This page covers what protects a recording when something goes wrong: what is built, how each part
was tested, and what is still pending. Three levels of evidence are kept apart throughout:

- **Synthetic**: automated tests with generated picture and sound. Run in CI. No capture hardware.
- **Hardware**: on the Fedora workstation with the USB-Live2. **Mostly pending**; the list at the end says
  what has passed, all with a PlayStation 2 as the source.
- **Real VHS**: with a deck and tapes. Pending.

A synthetic pass is not hardware verification.

## Status in one view

| Plan section | Built | Synthetic tests | Connected to the recorder and window | Hardware |
| --- | --- | --- | --- | --- |
| 2.1 Health numbers | `capture.reliability.health` | pass | yes: Status panel while recording | pending |
| 2.2 Signal-loss events | `capture.reliability.signal_events` | pass | yes: live warnings, saved with the session | pending |
| 2.3 Device handling | `capture.reliability.device` | pass (made-up /dev and /sys, stand-in FFmpeg) | yes: device picker, Test button, presence and identity, continuation as a linked part | pending |
| 2.4 Disk-space protection | `capture.reliability.disk` | pass | yes: check before recording, safe stop during | pending |
| 2.5 Crash recovery | `capture.recovery` | pass | yes: found at startup, Recover button, and the command line | pending |
| 2.6 Suspend inhibition | `capture.reliability.inhibit` | pass (stand-in for `systemd-inhibit`) | yes: held for each recording | pending |
| 2.7 Background verification queue | `capture.reliability.jobs`, `capture.verification`, `capture.ui.background_checks` | pass | yes: every recording's check is a queued background job | pending |
| 2.8 Workload management | `capture.reliability.workload` | pass | yes: checks and the conversion queue both give way to a recording under strain | pending |
| 2.11 Failure-injection matrix | `tests/reliability/` | pass, 12 of 12 rows | n/a | pending |
| 2.12 Hardware verification | n/a | n/a | n/a | pending |

`capture.recording.guard.RecordingGuard` is the single connection point: it takes the three callbacks the
recorder already provides (preview frame, meter audio, status) and drives the marker, suspend lock, disk
monitor, signal events, health numbers and device check from them, so the engine does not change. Two
tests run it against the real recorder with generated input (they need FFmpeg 7.1 or newer, so they run in
CI). The app window creates one for every recording; `tests/gui/test_reliability_window.py` records the
test signal through the window and checks the live numbers, the marker, and a low-disk stop.

One line of the engine changed for this: the master observer now writes `packets.jsonl` line by line.
With Python 3.15's larger default buffer the file was only written every 128 KiB (about every 12 seconds),
which made the live numbers lag and would have lost the last seconds of packet evidence in a crash. What
is written is unchanged.

Nothing in sections 2.1 to 2.8 and 2.11 is left to connect. Replacing a device mid-recording is not
attempted: a disconnection ends that recording (finalised if possible, otherwise recoverable) and the rest
of the tape continues as a new part. What remains is the hardware list at the end of this page.

A stop forced by low disk space or a vanished drive is stored as an **interrupted** recording, not a
normal end, even though the master is finalised cleanly and can pass its check.

All modules use the Python standard library only.

## Crash recovery

```sh
python -m capture.recovery ~/Videos/Capture            # list sessions and what is wrong with them
python -m capture.recovery ~/Videos/Capture --recover  # salvage those that need it
```

**Finding interrupted sessions.** `scan_library()` reads each session folder and never changes
anything. A session is interrupted when its master was never finalised, the recorder never saved
`report.json`, FFmpeg did not shut down cleanly, or a recording marker was left by a process that no
longer exists. Damaged or missing JSON files are listed as problems on that session and never stop the
scan. Sessions written by the existing recorder (no marker) are recognised.

**Why a header check.** ffprobe reports a plausible duration for a master that was never finalised (it
estimates one from the bitrate), so a positive duration does not prove a master is complete. FFmpeg
writes the Matroska Segment size only with the trailer; `container_state()` reads that field and
distinguishes `finalized`, `unfinalized` and `truncated`. The existing final check
("Master has no finalized duration") has this weakness and should use `container_state()` when the
modules are connected.

**Salvage.** `recover_session()`:

1. Opens the master read-only. It is never an output of any command, and its size and modification time
   (optionally its SHA-256, `--hash-master`) are compared before and after.
2. Creates a new folder `recovery/attempt-NNN/`. An attempt never reuses or overwrites an earlier one, so
   recovery can be retried.
3. Stream-copies the surviving FFV1 and PCM packets into `recovered.mkv` (no re-encode), which rebuilds
   the duration and seek index.
4. Decodes the copy completely with FFV1 slice CRC checking.
5. Compares it packet by packet (content hash and timestamps) with `source.framehash`, the input audit
   the recorder flushes while it runs. The audit and the master end at slightly different points after a
   crash; packets beyond the common part are counted on both sides and listed as unverifiable.
6. Writes `recovery.json` in the attempt folder and appends to `reports/recovery-history.json`.

A recovered recording has recording state `recovered` and integrity state `inconclusive` at best
(`failed` if content differs from the audit or CRC errors are found). It is never marked as a clean,
uninterrupted capture: nothing can show what the device delivered after the last surviving packet.

**Recording marker.** `RecordingMarker` writes `recording.marker.json` (process id, process start time,
boot id) when recording starts and removes it after the report is saved. A live marker makes the scan
report the session as `active` and makes recovery refuse to run.

### A whole master that was never checked

Capture can be closed or killed while FFmpeg lives on and finishes the master by itself. The file is
then whole, there is nothing to salvage, and no Recover button is shown; but no report was saved, so
nothing had checked it. The same is true of a recording cut short by an unplugged device when its check
was postponed. `inspect_session` marks both with `needs_check` (finished master, and either no report
or a report without a verdict).

These recordings are checked as "Check a recording when it finishes" says: automatically when Capture
opens, after one question, or later from **Diagnostics > Check recordings not yet checked**. Where the
report is missing, `capture.verification` builds a stand-in marked `reconstructed`, with no stop time
and `clean_exit` false. The master gets the full check (decode, comparison with the input audit,
timing); the end-of-recording lag cannot be checked because the stop time is unknown. The recording
state is always interrupted, and the result reads "Recording was interrupted. What was saved passed
its checks." with the reason first. A recording still in progress, or a master that was never
finished, is refused.

Seen on the hardware (2026-12-22, `kill -9` of Capture while recording from the USB-Live2): FFmpeg
finished a 33.3 s master that decodes cleanly, the Library showed it as interrupted, and nothing
checked it. That gap is what this closes. Not yet repeated on the hardware with this change.

### A recording cut short by an unplugged device

When the capture device is unplugged, FFmpeg finishes the master by itself and exits. The recorder's
report then says "Capture exited unexpectedly", the sound card's last moment is logged as an xrun (which
the check reports as "input/timestamp errors") and the master ends a little before the recorder noticed.
Those errors describe how the recording ended, not the state of the file, yet they used to make the
result read "Checks failed".

`capture.verification.device_loss` now re-reads the evidence after the check. The errors are taken out of
the integrity verdict only when all of this holds:

- `capture.log` shows the device going away ("No such device" or "Input/output error" on a capture input);
- the master was decoded in full and matches the input audit;
- every error is one a vanishing device causes: the unexpected exit, the master no longer growing, a
  cut-off preview picture, the master ending before the stop, and input warnings in the log;
- every input warning in the log comes at or after the line where the device went;
- any timestamp gap is in the last two seconds of its track, and the clock error left without those gaps
  is within the engine's allowance.

The result then reads "Recording stopped: The capture device stopped responding or was unplugged" and
"Recording was interrupted. What was saved passed its checks." The recording state stays interrupted,
`automatic_checks` is `incomplete` (never `pass`), and the errors are kept in `report.json` under
`device_loss.set_aside_errors`.

If anything is left unexplained the report is untouched and the result still reads "Checks failed", with
a line saying what the loss of the device does not explain. That covers a master that differs from what
the device delivered or cannot be decoded, a sound dropout logged before the unplug, a gap in the middle
of the recording, and sound that drifted from the device clock. A recording that had both a loss of the
picture signal earlier on and an unplug is also left as failed for now.

Recordings checked before this change keep their old result. Tested with made-up evidence built on the
log lines FFmpeg printed on the USB-Live2 (2026-12-22); not yet repeated on the hardware.

### Segmented recording: evaluated, not adopted

The question was whether splitting the master into segments would improve recovery. Finding: no, for the
current design. The master is already written in 100 ms Matroska clusters with every packet flushed, so
a hard kill loses well under a second: the test
`test_survived_duration_is_close_to_the_moment_of_the_crash` kills FFmpeg with SIGKILL and requires the
salvaged video to end within half a second of the last audited frame. Segmenting would add file
boundaries that the content and timing audit, the growing-file observer and the end-coverage check all
have to be taught about, which risks the guarantees the plan says to preserve, for no measurable gain.
What segments would protect against is damage to the middle of one large file; the archival checksums
and verified backups (2.9) address that better. Revisit only if hardware testing shows losses that
cluster flushing does not explain.

## Disk-space protection

- `estimate_bytes()` and `preflight()`: space needed for a recording (3.2 MB/s measured, plus 25% for
  noisy tape) against free space minus the reserve. Reports a missing or read-only folder in plain words.
- `DiskMonitor.sample()`: called about once a second. Uses the measured growth of the master, never less
  than half the expected rate, to estimate the time left. Levels: `ok`, `warning` (30 minutes left by
  default), `critical` (10 minutes), `stop`.
- **Finalisation reserve** (512 MB by default): `stop` is raised while the reserve is still free, so
  FFmpeg can write the trailer and the app its reports. Thresholds are a `DiskPolicy` for the settings page.
- A drive that disappears or turns read-only gives `stop` with a message that what was written is kept.
- `classify_write_error()` names the cause from an `OSError` or FFmpeg's log: `disk_full`, `read_only`,
  `storage_disconnected`.
- `new_session_folder()` and `refuse_overwrite()`: an existing folder or file is never reused.

**Observed:** when writes to the master fail, FFmpeg 6.1 logs the error but keeps running, because its
other outputs still work, while FFmpeg 9.0.3 (CI) exits with an error. The recorder must therefore handle
both: stop on "the master stopped growing" and treat an unexpected exit as an interruption. The disk-full
test accepts either and requires the surviving footage to be recoverable.

## Signal events

`SignalMonitor` keeps two kinds of evidence apart:

| Kind | Source | Certainty | Meaning |
| --- | --- | --- | --- |
| `write_stall`, `missing_frames`, `audio_missing` | packet times seen in the master file | proven | a capture fault |
| `timestamp_discontinuity` | stored timestamps | proven | timing jumped |
| `audio_clipping` | level meter | proven | input too loud |
| `blank_video`, `blue_screen`, `frozen_video`, `audio_silence`, `signal_loss` | preview picture and level meter | suspected | could be the tape's own content |

Suspected events need to last (2 s for blank or blue, 5 s frozen, 10 s silence), start at severity `info`
and only become a `warning` after 30 s. They never count as device failures and never pause background
work. Missing preview frames prove nothing, because the preview is allowed to drop frames.

Each disturbance is one event whose `start` is when it began and whose `end` is when the signal recovered
(`null` if it had not recovered when recording stopped). Recording continues throughout. Events are saved
to `evidence/signal-events.json` in the `capture.signal-events` format shared with the quality timeline.
The monitor reads only the 320x240 preview frame (a 432-sample grid) and the 8 kHz meter audio, so it
cannot slow the recording.

Thresholds for black level, blue dominance and silence are first estimates from generated pictures. They
need tuning against the USB-Live2's real no-signal output and real tape noise.

### Sound levels and the device's constant offset

The USB-Live2 delivers its sound riding on a large constant (DC) offset: about +4100 counts on the left
and +3850 on the right, roughly -18 dBFS (measured on the hardware, 2026-12-22). A raw peak reading
therefore never drops, even with the audio leads unplugged, so silence was never detected and the meters
sat near -18 dBFS. `LevelTracker` now follows each channel's offset slowly (about one second) and measures
the sound with it removed:

- **Silence** is judged on the offset-free RMS level, below about -55 dBFS (`silence_level`). On the
  hardware the level was about -40 dB with a player connected and -67 dB with the leads out.
- **Meters and the health numbers** show the offset-free peak.
- **Clipping** is still judged on the raw samples, because that is what actually clips.
- **The master is not changed.** It keeps the device's samples exactly as they arrived, offset included.
  Removing the offset in a viewing copy is a restoration choice, not something capture does.

With silence detected, pulling every lead now also raises the combined "Picture and sound both look lost"
warning. The -55 dBFS threshold comes from one measurement and should be re-checked with a tape.

### A lost picture signal and the post-capture check

When the picture signal drops out and comes back, the device skips one or two frames each time. The
master holds exactly what arrived, with small gaps in its video timestamps. The engine's check reports
them as "timestamp discontinuities" and "clock span errors", which used to fail the recording. Real tapes
with dropouts do the same.

`capture.verification.signal_loss` runs after the engine's check and turns those two errors into a
separate outcome **only when all of this holds**:

1. they are the only errors (a content mismatch, a late end, an audio timing error and so on still fail);
2. the sound has no gaps;
3. every video gap lies inside, or within 2 seconds of, a picture-loss event noted while recording
   (blue screen, blank picture, combined signal loss, missing frames, write stall); a merely still picture
   does not count;
4. the clock error left is within the engine's own allowance, once the gaps (positive and negative) and
   the device's drift while it had no signal are taken out. Drift outside a noted loss is not excused.

Then the report keeps the errors under `signal_loss.set_aside_errors`, lists the gaps and the times the
signal was lost, and `automatic_checks` becomes `signal_loss`, never `pass`. The session shows integrity
"passed" (the master matches what was captured) with signal quality "severe problems"; the Record tab says
"Saved, but the picture signal was lost" with the times and how many pictures are missing; `tape.json` says
`"checks": "signal_loss"`. If any condition fails the report is left exactly as the engine wrote it, with a
`signal_loss.why_not` note, and the recording fails as before. The engine is not changed.

Checked against the hardware recording (2026-12-22, composite lead pulled and put back twice on the
USB-Live2, re-run of the check on a copy of that recording): the outcome is `signal_loss` with no errors
left. All seven gaps matched the two blue-screen events; they were at most 0.6 s before an event began and
0.15 s after one ended, and summed to 144 ms of the 206 ms video clock error. The other 58 ms was drift
while the signal was lost (`drift_while_lost_seconds` 0.0578), leaving 1.6 ms. Not yet checked: real tape
dropouts, and whether the 2 second margin suits them.

## Health numbers

`HealthTracker.packet()` takes the packet records the master observer already produces;
`snapshot()` returns everything the dashboard in 2.1 lists: duration, master size, write rate and time
since the last write, free space and recording time left, frame and sample counts, measured frame rate,
`missing_frames` (proven, from timestamp gaps) and `suspected_repeats` (from picture analysis) as
separate fields, timestamp discontinuities, audio clock deviation, levels, clipping, silence, active
signal events and device connection.

## Devices

- `DevicePresence`: whether the V4L2 node and ALSA card still exist.
- `hardware_identity()`: USB vendor and product id, serial number or port, and driver, from sysfs. Works
  for any V4L2 USB device.
- `classify_capture_failure()`: reads FFmpeg's log for `device_disconnected` and the storage causes. The
  exact lines FFmpeg prints when the USB-Live2 is unplugged are not yet confirmed on hardware.
- `continuation_folder()`: after an interruption, creates `<Tape> part N` and links the parts with a
  small `part.json` in each. The earlier part's recordings are not touched.

### In the window

- **Device row** (Record tab): every V4L2 capture device is listed with the sound card on the same USB
  device (`list_capture_devices`). The picker only appears when more than one device is connected. The
  choice is remembered by hardware identity (USB ids and serial number or port), not by `/dev/videoN`,
  which changes between boots. A USB-Live2 is preferred; a device with no sound card is never picked by
  itself and is labelled "no sound found". The USB-Live2 lookup that was proven on the hardware is still
  used first for that device.
- **Test button**: stops the preview, reads from the device for three seconds with the recorder's own
  settings into FFmpeg's null output (no file is written), and reports how many pictures arrived or what
  went wrong (not connected, in use, no permission, too few pictures, no sound card). It proves the device
  opens and delivers frames now; it says nothing about picture quality or a tape.
- **Continue this tape as a new part**: offered after an interrupted recording, and again after the app has
  been closed and reopened: if the newest recording in the folder was interrupted and has no later part,
  the Record tab says so when it opens, with the reason, and shows "Continue “<tape>” as a new part". Any
  interrupted recording can also be chosen in the Library with **Continue tape…**, which takes it to the
  Record tab. A finished file needs no recovery, so no Recover button is shown for it; that is correct.
  When a recording ends by itself the result now starts with the reason in plain words ("Recording stopped:
  The capture device stopped responding or was unplugged"). The new session is named
  `<first session> part N` and both get a small `part.json` linking them. The interrupted recording, its
  master and its evidence are not changed.

How the sound card is paired, and the exact FFmpeg messages for a busy or unplugged USB-Live2, have only
been exercised against made-up system files. They are on the hardware list below.

## Suspend

The Record tab has a "Keep the screen on while recording" option (off by default, remembered). Sleep is
always blocked during a recording; the option also blocks screen blanking and locking.

`SuspendInhibitor` takes a logind lock through `systemd-inhibit --what=sleep:handle-lid-switch
--mode=block` for the length of a recording. logind ignores a plain sleep lock when a laptop's lid is
closed, hence the lid lock; if that is refused it falls back to `sleep` alone and warns. Screen locking is unaffected. `display_awake=True` adds `idle`.

The lock is owned by a helper process that only reads from a pipe held by the app. If the app exits,
crashes or is killed, the pipe closes and the lock is released; a test kills the app with SIGKILL and
checks this. To verify on Fedora: that GNOME's automatic suspend honours the lock, and whether
`idle` keeps the display on under GNOME or a session-level inhibit is needed as well.

## Background jobs and workload

- `JobQueue`: one JSON file, rewritten atomically. Pending work survives restarts. A job that was running
  when the app died is found at the next start: the orphaned process is stopped, its partial outputs are
  removed, and it is queued again. Jobs may never list a master or evidence file as an output.
- `BackgroundRunner`: runs jobs as separate processes at `nice 19` and idle I/O class, reads progress,
  pauses and resumes them (SIGSTOP/SIGCONT), and records failures on the job. A failing job cannot raise
  into the recorder.
- `integrity_state()`: `pending` or `checking` until the verification job has finished, including while
  postponed. A recording awaiting verification is never shown as verified.
- `WorkloadGovernor`: one background job while recording, most important kind first (verification,
  conversion, restoration, thumbnails, indexing). All background work pauses when the master has not grown
  for 1.5 s, disk space is critical, a proven capture fault is active, frames go missing, or the load
  average is above 85% of the CPUs. It resumes after 30 calm seconds.

### How the window uses them

When a recording stops, the recorder finishes the file, saves its report and returns the window to
"Ready" at once: the next tape can start while the last one is checked. The check itself is unchanged
(full decode with CRC checking, comparison with the input audit, timing checks, then provenance and
checksums); it now runs as its own process, `python -m capture.verification <session folder>`, queued in
`<state folder>/background-checks.json` and logged under `<state folder>/logs/checks/`.

- Until the check reaches a verdict the session's integrity is `pending` or `checking`, `tape.json` says
  `"checks": "pending"`, the Record tab says "Saved. The master is being checked in the background", and
  nothing announces the recording as checked. The Library lists it straight away.
- While another recording runs, at most one check runs beside it and it is paused the moment the
  recording shows strain (see the governor's rules above).
- A check cut off by closing the app, a crash or a power cut starts again from the beginning at the next
  start. Its half-written derived files (`decoded.framehash`, `decode.log`, `master-metadata.json`) are
  removed first; the master and the capture evidence are never touched. A finished recording found at
  startup without a verdict is queued the same way.
- A check that cannot run to the end (it crashed, or its files are unreadable) leaves the session
  `inconclusive`, never passed, with the reason shown and kept in the log. It is tried again at the next
  start.
- Closing the window is refused only while a recording is in progress. With only a check running the
  window closes and the check is queued again.

**Conversions.** The Convert tab keeps its own queue (see `docs/` for export). Once a second the window
asks a second governor the same question and, through `PauseSwitch`, freezes the conversion queue while a
recording is under strain and releases it when the recording has been steady for 30 seconds or has ended.
Only work paused this way is resumed: a queue the operator paused, or never started, is left alone.
`tests/gui/test_recording.py` records the test signal while a lossless conversion of another tape runs and
requires no missing frames, a passing check, and the conversion finishing afterwards (CI only).

Tests: `tests/gui/test_background_checks.py` (queue, pause under strain, one job beside a recording,
restart after an interruption, postponing, a failed check never reading as passed) with stand-in check
commands, `tests/reliability/test_verification.py` (refusals), and in `tests/gui/test_recording.py` the
real recorder and real check on the test signal, including recording a second tape while the first is
being checked with no missing frames (CI only: needs FFmpeg 7.1 or newer). None of this is a hardware
result.

## Failure-injection matrix (2.11)

`tests/reliability/test_failure_matrix.py` has one test per row. Fixtures are in
`tests/reliability/faults.py`; they record generated PAL-shaped picture and sound with the recorder's
master settings and then break things.

| Failure | Expected outcome | How it is injected | Synthetic | Hardware |
| --- | --- | --- | --- | --- |
| Application crash | Interrupted session discovered | FFmpeg killed, marker of a dead process left | pass | pending |
| FFmpeg crash | Surviving files preserved | SIGKILL mid-recording; every file hashed before and after recovery | pass | pending |
| USB removal | Partial recording retained | Recorder killed with the kernel's "No such device" in the log | pass (stand-in) | pending |
| Composite removal | Disturbance recorded and handled | Programme, then blue screen and silence | pass | pending |
| Signal restored | Recovery detected | Programme returns; event gets its end time | pass | pending |
| Low disk space | Controlled recording stop | Free space counted down against a real growing master | pass | pending |
| Disk full | Recoverable files preserved | Master writes fail mid-recording (file size limit); real ENOSPC message via `/dev/full` | pass | pending |
| Storage disconnected | Clear failure and recovery state | Folder disappears | pass | pending |
| Corrupted metadata | Library remains operational | Garbage in `session.json`, `report.json`, `tape.json` | pass (scan level) | n/a |
| Interrupted verification | Job restarts or resumes | App killed while a verification job runs | pass | pending |
| Conversion crash | Master remains untouched | Converter killed mid-file; session hashed before and after | pass | pending |
| Power interruption | Recovery attempted without overwriting | Master and audit cut at arbitrary bytes; recovery run twice | pass (stand-in) | pending |

"Stand-in" rows imitate the effect of a physical event. The library window's own handling of corrupted
metadata belongs to the GUI tests.

## Hardware verification still to do (2.12)

None of these can be claimed from the tests above. Ticked items passed on 2026-12-22 with the
USB-Live2 and a PlayStation 2.

- [x] Stop button during recording
- [x] Window close during recording: the app refuses to close, shows "Stop the recording and wait for
      the file to be finished before closing." with OK, and the recording carries on undisturbed
- [x] Recording timer completion
- [x] USB disconnection, 2026-12-22 on the USB-Live2: 18 s kept, file finalised, marked interrupted, disconnection event saved. FFmpeg's lines were `ioctl(VIDIOC_DQBUF): No such device`, an ALSA xrun, then `ALSA read error: No such device`, which the classifier recognises.
- [ ] Unplug the USB-Live2 mid-recording again: the result should read "Recording was interrupted. What was
  saved passed its checks", not "Checks failed"
- [ ] Composite lead removal and reconnection (also: tune blank and blue thresholds)
- [ ] Audio interruption
- [ ] Three-hour continuous PS2 capture
- [ ] Four-hour sustained recording acceptance test
- [ ] Concurrent recording and background verification
- [ ] Concurrent recording and conversion under controlled load
- [ ] Suspend inhibition on the Fedora desktop
- [ ] Resource usage and memory growth assessment
- [ ] Real disk-full run on the workstation (small test partition)
- [ ] Audio leads out for 15 s: "The sound is silent" appears, and the meters fall (offset removal)
- [x] Composite lead out and back: the check ends as signal loss with the right times (re-run on the 2026-12-22 recording; the on-screen wording has not been looked at on the hardware)
- [x] Device row: the USB-Live2 is listed with its own sound card (and a webcam, if present, is not picked)
- [x] Test button on the USB-Live2: working, unplugged, and while another program holds the device
- [x] Continue as a new part after a real USB disconnection, without closing the app
- [ ] Continue as a new part after closing and reopening the app
- [ ] "Keep the screen on" option really stops blanking and locking on the Fedora desktop

- [ ] Kill Capture while recording, reopen it: the finished master is checked and shown as interrupted, with the reason

## Running the tests

```sh
python -m pytest tests/reliability
```
