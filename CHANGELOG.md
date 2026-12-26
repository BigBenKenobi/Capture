# Changelog

All notable changes to Capture are recorded here. Versions follow the roadmap in the
development plan (v0.2 engineering foundation, v0.3 reliable recording, and so on).

## Unreleased

Work for v0.3 and later goes here.

### Added

- Re-check reminder. When a stored recording has not been re-read against its checksums for
  180 days, the Library shows a reminder naming the recordings that are due, with a button that
  checks them all one after another. The number of days is a setting (0 turns it off), and a
  desktop notification about it is sent at most once a week. Looking for due recordings reads
  only small history files and never happens while recording.

### Documentation

- The README is now a short introduction. The recorder's test evidence and hardware checklist
  moved, unchanged, to `docs/hardware-verification.md`, without links to files on one computer.
- The guides no longer point to a release that does not exist, say that a check can run while
  the next tape records, and list the USB-Live2 checks that passed on 22 December.
- `docs/architecture.md` describes the packages that exist now.
- The README and guides say what the first real VHS recording showed and what is still
  untested, and cover removed recordings, continuing a tape from the Library, recovered
  copies, FAT32 drives, and starting Capture twice.
- Removed an unused empty package (`capture.devices`), a duplicate icon and two out-of-date
  screenshots.

### Fixed

- The window fits a small laptop screen. It could not be made smaller than about 1300 by 800,
  which put buttons off a 1366 by 768 screen. Each tab now scrolls when the window is smaller
  than it needs, the window can shrink to 900 by 560, and it opens at a size the screen has.
- The Convert tab no longer freezes the window while FFmpeg draws a preview, prepares an
  audio audition or measures levels. These run in the background; a preview asked for while
  one is being drawn is drawn next, never two at once.
- Smaller fixes: "Convert automatically after each good recording" starts unticked, as the
  guide says; the Record tab no longer shows a bare "Device" label with the test signal; "Save
  details" in the Library stays in view below the form; the Edit tab asks before starting an
  export while a tape is recording; folder names and error text are shown literally in
  result messages.
- End-of-tape detection now recognises static (snow), which many players show after the
  last recording instead of a blue or black screen. Static is only named when the picture
  has no structure and nothing carries over from one second to the next, so a noisy or
  black-and-white picture does not count. Measured on generated static, not yet on a player.
- A drive formatted as FAT32 cannot hold a file over 4 GB. Recording to one is now refused
  before it starts (unless a stop timer keeps the file under the limit), and a backup to one
  is refused before anything is copied, each with a plain explanation. Before, the recording
  was cut off at about 20 minutes as "disk full" and the backup failed part-way.
- The space check before a recording uses the reserve chosen in Settings, like the watch
  during the recording, instead of the built-in default.
- A recovered recording can now be used. Convert accepts an interrupted master once it has
  been recovered (it used to refuse it for having no length), and "Play master" in the
  Library opens the recovered copy, which players can seek in. Recovery first checks that
  the disk has room for the copy and refuses, before writing anything, when it has not.
- The Library has "Removed recordings…": put a removed recording back, or delete it for good
  after typing its name. Until now the trash could only be emptied by hand in a file manager.
  A recording removed on purpose is no longer reported as "No longer on disk".
- The Queue tab and the "recording finished" notification no longer wait for the background
  check, which can run long after a three hour tape stops. The queue marks the tape recorded
  and sets up the next one when the file is saved; the notification is sent then, and the
  check's result follows as its own notification. A recording that never started is marked
  in the queue and announced as a problem. The notification's reason now always comes from
  the recording it is about. The automatic viewing copy still waits for a passed check.
- Closing a laptop's lid during a recording no longer puts the computer to sleep. The sleep
  block did not cover the lid; Capture now also holds the lid lock, and says so at the start
  of a recording when the system refuses it. Not yet tried on a laptop.
- A recording that could not start (device busy, unplugged, no permission) said "Saved" and
  offered to continue the tape. It now says that the recording did not start and why, and
  nothing is queued for checking.
- A tape is no longer stopped by a brief hiccup. A disk that falls behind for two seconds, a
  change of the computer's clock or an odd timestamp in the live view each used to end the
  recording; these rules came from the test runs. The recording now carries on, the event is
  noted in the result, and the check afterwards still judges the master. A master that stays
  behind for 30 seconds still stops the recording. Verification runs keep the strict rules.
- Details saved in the Library (or added by the Queue tab) while a tape was still recording
  were erased when the recording finished. They are kept now.
- Starting Capture a second time opens no second window. Two windows shared the same job
  files: the second stopped the first's background check and deleted the unfinished file of
  a running conversion. The second start now brings the first window forward and says so.
- The live view stuttered before and during a recording, although the recording itself was
  complete. It showed every second frame, chosen by a filter that rounds the capture device's
  slightly uneven timestamps, so the picture moved one, two or three frames at a time. It now
  shows every frame of the tape (25 a second) in step with the device, draws each as soon as it
  arrives, and skips a picture rather than falling behind when the screen is busy. The recording
  path is unchanged. Seen on the first real VHS tape.
- A recording cut short by an unplugged capture device no longer reads as "Checks failed" when the
  saved file is sound. The errors that only describe how the recording ended are set aside, and the
  result says the recording was interrupted and that what was saved passed its checks. A master with
  real damage, or an error the unplug does not explain, still fails.
- Viewing copies of a recording whose first frame arrived more than a quarter of a second late
  were made correctly and then discarded, because the expected length included that delay. Seen
  on the first real VHS tape.
- A recording whose master was finished but never checked is now checked: Capture closed or
  crashed while recording (FFmpeg finishes the file by itself), or a recording cut short by an
  unplugged device with its check postponed. It follows the "check a recording when it finishes"
  setting, and its result still says the recording was interrupted and why.
- Record tab: "Monitor only" and "Keep the screen on while recording" were cut short on desktops
  with a wider font. The control panel now sizes itself to its widest row.
- The hardware check lists now state what closing the window during a recording should do: the
  app refuses to close and keeps recording. The behaviour itself is unchanged.
- Guides: the Recover button appears only when a recording's file was never finished (a crash
  or power cut). After an unplugged device the part is kept, finished and marked interrupted.

### Changed

- Every setting now takes effect: background-check limits, default capture and audio device,
  default video input, default backup folder, default restoration preset, default
  calibration profile, and whether a finished recording is checked automatically, on
  request, or later. A postponed check leaves the recording marked "not yet checked" and is
  started from **Diagnostics > Check recordings not yet checked**.
- Removed the "write checksums after recording" setting, which nothing acted on. Checksums are
  always written.

## 0.2.0 (22 December 2026): engineering foundation

### Added
- Installable Python package `capture` (`pyproject.toml`, `src/` layout) with the version in
  `capture.__version__`.
- `capture` launch command: the desktop app by default, plus `capture record`,
  `capture preview-check`, `capture check-ffmpeg` and `capture --version`.
- GitHub Actions CI in a Fedora 45 container: FFmpeg feature validation, the full test suite
  with offscreen Qt, the synthetic preview verification, ruff lint and format checks, and
  incremental mypy. Logs and diagnostics are kept as artifacts when a run fails.
- `hardware` and `vhs` test markers. Those tests are reported as PENDING unless run with
  `--hardware` / `--vhs`.
- `docs/architecture.md`.
- Restoration and export engine (`capture.restoration`, `capture.conversion`): versioned
  conversion recipes, eight export profiles, single/double-rate deinterlacing with optional
  QTGMC, picture and sound restoration filters, colour and aspect handling, a persistent
  conversion queue, output validation, conversion records and history, and
  `python -m capture.conversion.cli`. See `docs/restoration-and-export.md`.
- Faster start: the app asks FFmpeg what it supports once per run instead of each time a
  window is built, and asks again only when the FFmpeg program changes.
- H.264 export on stock Fedora: where FFmpeg has no x264, H.264 viewing copies are encoded
  with OpenH264 instead. The app names the encoder and the trade-off (bigger files) before
  queuing, and explains how to install x264/x265 from RPM Fusion. H.265 has no stand-in.
- The setup check reports OpenH264 as able to make H.264 copies, and recommends RPM Fusion's
  `libavcodec-freeworld` (which replaces nothing) for x264 and x265.
- The Convert tab now runs on that engine (`capture.ui.conversion_tab`): export profiles,
  restoration presets with per-filter reset, before/after and split-screen preview, sound
  preview and clipping check, and a queue that survives closing the app, pauses while
  recording and can be paused, cancelled, retried and reordered. Field order and audio sync
  come from the recording's calibration when it has one. Conversion records are now
  `<name>.convert.json` and `<name>.convert.log`. The old `capture.ui.convert_tab` is removed.
- Versioned metadata: `schema_version` in `session.json`, `tape.json`, `report.json` and
  conversion recipes, with in-memory migrations that never rewrite a file just to open it.
- Atomic, fsynced metadata writes (`capture.metadata.atomic`).
- Recording state model: recording, integrity, signal quality, physical sync and archive
  states are stored separately in `session.json` with a history of changes.
- The Library shows the recording state and the integrity result side by side, and lists
  sessions with damaged or missing metadata with a warning instead of failing.

- Recording reliability (Milestone 2, `docs/reliability.md`):
  - Interrupted recordings are found when the app starts and can be recovered into a separate
    file with one button, or with `python -m capture.recovery`. The master is never modified
    and a recovered recording is never labelled clean.
  - Disk-space check before recording and a safe automatic stop, with a finalisation reserve,
    before the disk fills; a missing or read-only drive is explained.
  - Live capture health in the Record tab: frames, proven missing frames, frame rate, audio
    clock, device connection and plain-language signal warnings. Signal events are saved to
    `evidence/signal-events.json`.
  - The computer is kept from suspending while recording, and released even after a crash.
  - The post-capture check runs in the background, so the next tape can start as soon as the
    last one is saved. A recording is never shown as checked before its check has finished, the
    check pauses if the new recording shows any strain, and an interrupted check starts again
    the next time the app runs. `python -m capture.verification <session>` runs it by hand.
  - Capture device picker (shown when more than one device is connected, remembered by
    hardware identity), a "Test" button that reads from the device without recording, an
    option to keep the screen on, and "Continue this tape as a new part" after an
    interrupted recording.
  - Conversions pause by themselves while a recording shows strain and carry on afterwards.
  - Found on the USB-Live2: its sound carries a constant offset, so silence was never detected
    and the meters could not fall. Levels are now measured with the offset removed (the
    master is unchanged). A picture signal that drops out and returns no longer fails the
    check when every gap matches a noted loss: the result is "Saved, but the picture signal
    was lost", with the times. Unexplained gaps still fail.
  - An interrupted tape can be continued after Capture has been closed and reopened: the
    Record tab offers it when it opens, and the Library has "Continue tape…". The reason a
    recording stopped by itself is now said first, in plain words.
  - Failure-injection tests for all twelve scenarios in the plan. Hardware checks are pending.

- Calibration tools (`capture.calibration`, Milestone 3), usable from
  `python -m capture.calibration` until the app screens arrive:
  - Field-order measurement from the picture, with a confidence level and an explicit
    "unknown" when the evidence is thin; TFF/BFF side-by-side preview at full temporal
    resolution; per-tape overrides. A tape never inherits the previous tape's field order.
  - Audio sync measurement from flash-and-click or clapper cues, or hand-picked cue pairs:
    constant offset, drift and sudden jumps are reported separately. Sign convention: audio
    cue time minus video cue time, positive means late audio. Corrections are described for
    derived copies only; the master is never retimed.
  - Device calibration profiles with import and export, and per-session overrides.
  - End-of-tape monitoring: monitor only (default), cancellable automatic stop, or fixed
    duration.
  - Scans of finished masters for blank picture, blue screen, silence, clipping, timestamp
    gaps and repeated frames.
- Quality event timeline model (`capture.events`): merges live signal events, scan results
  and bookmarks; jump targets; reports as text, Markdown, CSV and JSON.
- `docs/calibration.md`: the calibration and audio sync guide, including tolerances.
- End-of-tape controls on the Record tab: monitor only (default) or automatic stop after a
  chosen blank time, judged from the live picture, with a countdown, a "Keep recording"
  cancel button and a decision log saved with the session and shown on the timeline.
- Calibrate tab in the app: side-by-side TFF/BFF field-order preview with slow motion and
  field and frame stepping, field-order measurement and per-tape override; audio sync
  measurement with a waveform and hand-picked cue pairs; the quality event timeline with
  jump-to-event, bookmarks, master scan and report export; device profiles with import and
  export.
- NumPy is now a dependency (`python3-numpy` on Fedora), used for picture and sound analysis.
- Persistent rotating application log, per-conversion logs, crash reports for unhandled
  exceptions on any thread, a "Copy technical details" button and an exportable diagnostic
  report (`capture diagnostics`, and the Diagnostics menu in the window).

- A "Test signal (no hardware)" source on the Record tab. It records the engine's generated
  PAL signal through the same recorder as a tape, marks the session `synthetic`, and lets
  the whole record, check, library and convert workflow be tried and tested without a
  capture device.
- Offscreen GUI tests for start-up, source selection, record, stop, the recording timer,
  closing the window while recording, post-capture checks, the Library, the conversion
  queue (create, complete, cancel, fail), invalid settings, missing FFmpeg and damaged
  metadata.

### Fixed
- Starting a recording into a folder that did not exist yet raised an error when a stop
  timer was set.
- A failed or cancelled conversion could delete a file that already existed at its output
  path. Only an output the job itself created is removed now.
- An unexpected error on the recorder thread left the window stuck in "recording".
- An early stop is no longer recorded as a plain "pass". It is "stopped early" with its own
  integrity result. Sessions recorded before this change are reinterpreted when loaded;
  their files are unchanged.
- A damaged `tape.json` or `report.json` could stop the Library or Convert tab from loading.

### Fixed

- Record tab: "Monitor only" and "Keep the screen on while recording" were cut short on desktops
  with a wider font. The control panel now sizes itself to its widest row.
- The hardware check lists now state what closing the window during a recording should do: the
  app refuses to close and keeps recording. The behaviour itself is unchanged.

### Changed
- The scripts in `examples/` moved into the package unchanged in behaviour:
  `capture.engine.preview_check`, `capture.engine.hardware_capture`,
  `capture.ui.main_window` and `capture.ui.convert_tab` (since replaced by
  `capture.ui.conversion_tab`). The files in `examples/` are now
  thin launchers, so every existing command keeps working.
- Tests moved to `tests/unit/` and `tests/integration/` and run under pytest.
- An installed copy records to `~/Videos/Capture` by default. A source checkout keeps using
  `<checkout>/captures`, so existing sessions stay visible. A folder chosen in the app is
  remembered as before.

- Release preparation (Milestone 6, first part):
  - Settings store (`capture.settings.store`): one versioned, atomically written file in
    `~/.config/capture`, covering every setting in plan section 6.1, with validation, import,
    export and restore defaults. A damaged settings file is set aside, never deleted.
    `capture settings` shows and changes settings from a terminal.
  - First-run setup checks (`capture.firstrun`, `capture setup-check`): FFmpeg presence, version
    and features, viewing-copy encoders, capture and audio device discovery and permissions,
    the recording folder, free space, and an optional ten-second test recording, each with a
    plain-language explanation and fix.
  - Fedora RPM (`packaging/`): spec, desktop launcher, icon and software-centre metadata, with a
    reproducible build script. The package has no scripts and owns nothing outside `/usr`.
  - Package workflow: builds the RPM twice and compares, then tests clean install, upgrade and
    removal on Fedora 45, proving that an existing recording and settings are byte-identical
    afterwards. A `v*` tag publishes the RPM, source RPM and checksums as a GitHub release.
  - Capture is now licensed under GPL-3.0-or-later (`LICENSE`), chosen by the project owner.
    `docs/licensing.md` reviews the licence of every dependency,
    with `docs/packaging.md` and `docs/settings-and-setup.md`.
  - Settings window (Settings button or Ctrl+,) and a first-run setup window that shows the
    checks in plain language; the window's size, position and tab are remembered.
  - Interface polish: About box with the licence and Qt notice, keyboard shortcuts (Ctrl+R to
    start recording, F11 full-screen preview, Ctrl+1 to 9 for tabs, F1 for the guide), names
    and descriptions for screen readers, visible keyboard focus, a sharper preview on
    high-DPI screens, and button colours darkened to meet WCAG AA contrast (checked by tests).
  - The notification, disk-space threshold and "keep the display awake" settings now take
    effect in the app.
  - User guide in `docs/guide/`: fourteen guides from quick start to known limitations,
    installed with the RPM.

## 0.1.0 (baseline, commit ae43552)

- Lossless FFV1 + PCM Matroska capture from a PAL USB-Live2 with input-versus-decoded
  content auditing, timestamp verification and audio clock monitoring.
- Desktop app with Record, Convert and Library tabs.
- 47 regression tests. Hardware evidence: 60-second and 30-minute PS2 captures and the
  command-line shutdown cases (20 December 2026). Field order and physical audio sync on a
  real tape are still pending.
