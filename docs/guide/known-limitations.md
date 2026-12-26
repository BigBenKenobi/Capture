# Known limitations

Capture is at a pre-release stage. This page lists, plainly, what it does not do yet and
what has not been proven.

## The most important one

**Capture has only been tried once with a VHS player and a real tape.** Everything has been
tested with generated signals, and the recorder has been tested on the Fedora workstation
with a USB-Live2 and a PAL PlayStation 2. Until real-tape validation is done, do not treat a
"passed" recording of an irreplaceable tape as the end of the matter: watch the result, keep
the tape, and back up.

## Seen on a real VHS tape so far

One five-minute recording on 23 December 2026, on a Fedora laptop with a USB-Live2:

- All 7,502 frames were in the master, with no gaps or repeats.
- The tape measured as top field first. Other tapes and players may differ.
- It showed up two faults, both since corrected: a stuttering live view, and viewing copies
  that were made correctly and then thrown away. The live view fix has not been watched with
  a tape yet.

## Still to be validated with real VHS tapes

- [ ] Field order confirmed on moving VHS footage.
- [ ] Physical audio synchronisation measured, and drift assessed over a full tape.
- [ ] Sync tolerances confirmed or revised.
- [ ] Tracking disturbances and head-switching noise inspected.
- [ ] Blank sections between programmes and recording across programme boundaries.
- [ ] Signal recovery after a disturbance, and badly degraded footage.
- [ ] End-of-tape detection on a real tape.
- [ ] At least one complete full-length tape captured and reviewed.
- [ ] Restoration presets tuned on real footage.

## Tested on the workstation with the USB-Live2

Passed on 22 December 2026, with a PlayStation 2 as the source and Capture run from a copy
of the repository:

- [x] Stop button and recording timer, in the app.
- [x] Trying to close the window during a recording: the app refuses and keeps recording.
- [x] The device list and the **Test** button: working, unplugged, and in use by another program.
- [x] Unplugging the USB-Live2 during a recording, and continuing the tape as a new part.
- [x] Removing and reconnecting the composite lead.
- [x] The setup check's test recording from the USB-Live2.

## Still to be tested on the workstation with the USB-Live2

- [ ] The silence warning when the audio leads come out, since its fix.
- [ ] Continuing an interrupted tape after closing and reopening Capture.
- [ ] Checking a recording that a crash cut short, and the **Recover** button.
- [ ] Three-hour and four-hour continuous recordings, with memory use watched.
- [ ] Recording while a check or a conversion runs.
- [ ] Sleep prevention on the real desktop, and with a laptop's lid closed.
- [ ] The result shown after unplugging the USB-Live2, since it was reworded.
- [ ] Installing the RPM on the real machine and starting Capture from the application list.
- [ ] Desktop notifications.
- [ ] Backup of a multi-hour recording to an external drive.

## Hardware and formats

- Only the Hauppauge USB-Live2 is supported.
- Only PAL is supported. NTSC and SECAM are not.
- Only the composite input has been tested; S-Video is selectable but untested.
- Fedora Linux only. No Windows or macOS version.

## Features not finished

- **The re-check reminder only works while Capture is open.** Nothing runs in the background
  when the app is closed, so open Capture now and then for recordings you keep for years.
- **No live audio monitoring** through the computer's speakers while recording. Watch the
  sound meters instead.
- **Screen readers.** Controls are named for screen readers and everything can be reached
  from the keyboard, but this has been checked by automated tests only, not yet with a
  screen reader in use.
- **QTGMC** deinterlacing is optional and has not been verified with a real VapourSynth
  installation.
- **Playback of viewing copies** on a range of televisions and devices has not been checked.

## Distribution

- There is no packaged release yet: Capture is built from this repository. Automatic updates
  through COPR are not set up yet.
- No Flatpak.
- Fedora's own FFmpeg makes H.264 copies with OpenH264 (larger files than x264) and cannot make
  H.265 copies. RPM Fusion's `libavcodec-freeworld` (or its full `ffmpeg`) adds x264 and x265.

## Design limits you should know about

- A lossless master needs about 12 GB per hour.
- A recovered recording can never be certified complete: nothing can show what the device
  delivered after the last saved moment.
- Signal warnings (blank picture, silence, frozen picture) are suspicions. A fade to black
  or a quiet scene looks the same to the detector.
- The integrity check proves the master matches what the capture device delivered. It says
  nothing about the condition of the tape or the player.
