# Known limitations

Capture is at a pre-release stage. This page lists, plainly, what it does not do yet and
what has not been proven.

## The most important one

**Capture has not yet been validated with a VHS player and real tapes.** Everything has been
tested with generated signals, and the recorder has been tested on the Fedora workstation
with a USB-Live2 and a PAL PlayStation 2. Until real-tape validation is done, do not treat a
"passed" recording of an irreplaceable tape as the end of the matter: watch the result, keep
the tape, and back up.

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

## Still to be tested on the workstation with the USB-Live2

- [ ] Stop button and closing the window during a recording, in the app.
- [ ] Unplugging the USB-Live2 during a recording.
- [ ] Removing and reconnecting the composite lead; an audio interruption.
- [ ] Three-hour and four-hour continuous recordings, with memory use watched.
- [ ] Recording while a check or a conversion runs.
- [ ] Sleep prevention on the real desktop.
- [ ] Installing the RPM on the real machine and starting Capture from the application list.
- [ ] The first-run test recording from the USB-Live2.
- [ ] Desktop notifications.
- [ ] Backup of a multi-hour recording to an external drive.

## Hardware and formats

- Only the Hauppauge USB-Live2 is supported.
- Only PAL is supported. NTSC and SECAM are not.
- Only the composite input has been tested; S-Video is selectable but untested.
- Fedora Linux only. No Windows or macOS version.

## Features not finished

- **Screens in progress.** Tape details, timeline editing and the tape queue have complete,
  tested engines, but their screens are still being released. The Convert tab is being moved
  onto the new export engine.
- **Some settings are saved but not yet acted on.** Folders, the disk-space thresholds, keeping
  the display awake, window size and position, and the theme are connected. The
  notification, background-work, default-device, default-preset, calibration-profile and
  check-after-recording settings are stored but do not yet change what the app does.
- **Desktop notifications** are built and tested but the app does not send them yet.
- **Checking runs straight after recording.** Moving long checks into the background, so the
  next tape can start at once, is built but not connected.
- **Continuing after a disconnection as a new part** of the same tape is not connected.
- **No device picker.** Capture finds the USB-Live2 by itself.
- **No live audio monitoring** through the computer's speakers while recording. Watch the
  sound meters instead.
- **Screen readers.** Controls are named for screen readers and everything can be reached
  from the keyboard, but this has been checked by automated tests only, not yet with a
  screen reader in use.
- **QTGMC** deinterlacing is optional and has not been verified with a real VapourSynth
  installation.
- **Playback of viewing copies** on a range of televisions and devices has not been checked.

## Distribution

- Capture is installed from a downloaded RPM. Automatic updates through COPR are not set up
  yet.
- No Flatpak.
- Fedora's own FFmpeg cannot make H.264 or H.265 copies; that needs RPM Fusion's FFmpeg.

## Design limits you should know about

- A lossless master needs about 12 GB per hour.
- A recovered recording can never be certified complete: nothing can show what the device
  delivered after the last saved moment.
- Signal warnings (blank picture, silence, frozen picture) are suspicions. A fade to black
  or a quiet scene looks the same to the detector.
- The integrity check proves the master matches what the capture device delivered. It says
  nothing about the condition of the tape or the player.
