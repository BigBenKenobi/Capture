# Changelog

All notable changes to Capture are recorded here. Versions follow the roadmap in the
development plan (v0.2 engineering foundation, v0.3 reliable recording, and so on).

## Unreleased (0.2.0)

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
- Versioned metadata: `schema_version` in `session.json`, `tape.json`, `report.json` and
  conversion recipes, with in-memory migrations that never rewrite a file just to open it.
- Atomic, fsynced metadata writes (`capture.metadata.atomic`).
- Recording state model: recording, integrity, signal quality, physical sync and archive
  states are stored separately in `session.json` with a history of changes.
- The Library shows the recording state and the integrity result side by side, and lists
  sessions with damaged or missing metadata with a warning instead of failing.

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

### Changed
- The scripts in `examples/` moved into the package unchanged in behaviour:
  `capture.engine.preview_check`, `capture.engine.hardware_capture`,
  `capture.ui.main_window` and `capture.ui.convert_tab`. The files in `examples/` are now
  thin launchers, so every existing command keeps working.
- Tests moved to `tests/unit/` and `tests/integration/` and run under pytest.
- An installed copy records to `~/Videos/Capture` by default. A source checkout keeps using
  `<checkout>/captures`, so existing sessions stay visible. A folder chosen in the app is
  remembered as before.

## 0.1.0 (baseline, commit ae43552)

- Lossless FFV1 + PCM Matroska capture from a PAL USB-Live2 with input-versus-decoded
  content auditing, timestamp verification and audio clock monitoring.
- Desktop app with Record, Convert and Library tabs.
- 47 regression tests. Hardware evidence: 60-second and 30-minute PS2 captures and the
  command-line shutdown cases (20 December 2026). Field order and physical audio sync on a
  real tape are still pending.
