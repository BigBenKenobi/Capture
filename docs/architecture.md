# Capture architecture

Status: Milestone 1 (engineering foundation, v0.2) is complete in the cloud; see
[milestone-1-status.md](milestone-1-status.md) for what was verified where. This document
describes that foundation. Each later area has its own page in `docs/`.

## Layout

```
pyproject.toml          package metadata, the `capture` command, pytest / ruff / mypy settings
src/capture/
    __init__.py         __version__
    __main__.py         python3 -m capture
    app.py              the `capture` command and its subcommands
    engine/             the proven capture engine (moved from examples/, behaviour unchanged)
        preview_check.py      synthetic signal, FFmpeg capability check, preview transport checks
        hardware_capture.py   recorder, growing-master observer, input audit, validation, CLI
    ui/                 Qt (PySide6) window
        main_window.py        the window, the Record tab, theme, main()
        conversion_tab.py     Convert tab: profiles, restoration, previews, queue
        library_tab.py, edit_tab.py, queue_tab.py, calibrate_tab.py    the other tabs
        single_instance.py    keeps Capture to one window, because windows share job files
        recheck_reminder.py   the Library's reminder to check stored recordings again
    settings/           paths, the settings store (store.py) and `capture settings`;
                        see docs/settings-and-setup.md
    firstrun/           first-run setup checks and `capture setup-check`
    metadata/           versioned schemas, atomic writes, state model (Milestone 1.5 / 1.6)
    events/             quality events and the timeline model (format shared with the live detectors)
    calibration/        field order, audio sync, device profiles, end-of-tape monitor, master scans;
                        see docs/calibration.md
    recording/          recording lifecycle and the guard that watches a running recording
    reliability/        device handling, disk space, signal events, health, background jobs;
    recovery/ verification/   interrupted recordings and the post-capture check; see docs/reliability.md
    archive/ provenance/      checksums, verified backups, capture history; see docs/archival-integrity.md
    conversion/ restoration/  viewing copies and clean-up; see docs/restoration-and-export.md
    library/ editing/ workflow/ notifications/    see docs/tape-library-and-editing.md
    diagnostics/        logs, crash reports, version details and the diagnostic export
    resources/          icons used by the window
examples/               thin launchers kept so the earlier commands still work
tests/
    unit/               fast, no FFmpeg needed
    integration/        run FFmpeg on generated input (skipped when FFmpeg is absent)
    gui/                offscreen Qt tests
    reliability/        interrupted recordings and fault injection
    calibration/        field order, audio sync, profiles, end of tape
    hardware/           marked `hardware`; PENDING unless run with --hardware
```

## Rules that the layout enforces

1. **The engine is preserved.** `engine/preview_check.py` and `engine/hardware_capture.py`
   are the scripts that produced the evidence in [hardware-verification.md](hardware-verification.md). They were moved, not
   rewritten: the only edits are import paths and the icon path. Lint and format rules do
   not reformat them (see the per-file settings in `pyproject.toml`). Changes to them need a
   documented reason and a regression test first.
2. **Dependencies point inward.** `ui` may import `engine` and every other package.
   `engine`, `metadata`, `settings` and the feature packages never import `ui` or PySide6
   at module import time, so they can be used and tested without a display.
   (`engine` opens its small verification window lazily, inside functions.)
3. **Standard library first.** NumPy is the only mandatory Python dependency, used for picture
   and sound measurements. PySide6 is needed only for the window. FFmpeg, ffprobe, `stdbuf`, `v4l2-ctl` and `arecord` are
   system tools, checked at start-up by `capture check-ffmpeg` and the recorder's preflight.
4. **Masters are never overwritten.** Every FFmpeg command that writes a file uses `-n`, and
   a session folder must be new (`mkdir(exist_ok=False)`).

## Behavioural guarantees carried over from the baseline (ae43552)

These are covered by the tests in `tests/integration/` and must not regress:

- The master is FFV1 level 3 with slice CRC, 720×576 `yuv422p`, plus 48 kHz stereo
  `pcm_s16le`, in Matroska. Fields are kept as captured.
- Audio and video share one timeline: one wall-clock origin is subtracted from both, and
  neither track is zeroed or stretched independently.
- Every frame and audio packet FFmpeg accepted is hashed at the input (`source.framehash`)
  and compared with a full decode of the saved master (`decoded.framehash`), including PTS,
  DTS and duration within Matroska's 1 ms rounding.
- A single ffprobe observes the growing master (`packets.jsonl`); the master must keep
  advancing on disk while the preview is stalled, and the preview may drop frames but can
  never block the recording.
- Stop, window close, Ctrl+C, SIGTERM and the duration limit all request graceful
  finalisation (SIGINT, then terminate after 10 s, then kill after a further 2 s). An
  escalation prevents a clean-exit result.
- A fixed-duration run that is stopped early is INCOMPLETE, never PASS; clean-up time does
  not count toward the requested duration.
- `hardware_verified` is always written as `false`. Automatic checks do not assert field
  order or physical audio sync.

## Metadata, schema versions and the state model

`capture.metadata` is standard library only and is shared by every part of the application.

- **Atomic writes** (`metadata/atomic.py`). `write_json_atomic` writes a temporary file in
  the same folder, fsyncs it, renames it over the target and fsyncs the folder. `read_json`
  returns a default for a missing, empty or damaged file and never raises for bad content;
  `read_json_checked` also says what was wrong. The engine's `write_json` now uses this.
- **Schema versions** (`metadata/schema.py`). Every document carries an integer
  `schema_version`. A document without one is legacy version 0. `upgrade()` migrates a copy
  in memory; opening a session never rewrites its files. A document from a newer Capture is
  loaded as far as it is understood and flagged. Current versions: session 1, tape 1,
  verification report 1, conversion recipe 1.
- **States** (`metadata/states.py`). Five independent states per recording:

  | State | Values |
  | --- | --- |
  | Recording | recording, complete, stopped_early, interrupted, recovered |
  | Integrity | pending, checking, passed, failed, inconclusive |
  | Signal quality | unknown, clean, warnings, severe_problems |
  | Physical sync | unverified, verified, correction_required |
  | Archive | local_only, backup_pending, backed_up, verified, verification_failed |

  They are stored in `session.json` under `state`, with a `history` of every change. An
  interrupted recording can only become recovered: `SessionState.change()` refuses to
  relabel it as complete. An intentional early stop is `stopped_early` and can still have
  integrity `passed`. This replaces the baseline behaviour where the app wrote
  `checks: "pass"` for an early stop while the report said `incomplete`.
- **Loading** (`metadata/session.py`). `load_session(folder)` always returns a
  `SessionRecord`. Problems (missing master, damaged JSON) are listed in `.problems`.
  Sessions recorded before the state model have their states derived from `report.json`
  each time; their files are not touched. A stored state of `recording` with no live
  recorder is reported as `interrupted`, and an unfinished check as `pending`.
- **Lifecycle** (`recording/lifecycle.py`). The command-line recorder and the app call
  `new_session_document`, `recording_finished`, `checking_started` and `checking_finished`.
  A state that cannot be written produces a warning and never stops a capture.

How a finished capture is classified:

| Report shows | Recording state |
| --- | --- |
| Clean exit, operator or timer stop, requested duration reached (or none requested) | complete |
| Clean exit, operator stop before a requested duration | stopped_early |
| No clean exit, terminate/kill escalation, or the engine stopped itself on a fault | interrupted |
| No report at all | interrupted |

| Report shows | Integrity |
| --- | --- |
| No verdict yet | pending |
| Any recorded error | failed |
| Verdict, no errors, audit results for both tracks | passed |
| Verdict but no audit results, or the master is missing | inconclusive |

## Logging and diagnostics

`capture.diagnostics` (standard library only):

- **Application log**: `~/.local/state/capture/logs/capture.log` (or under `XDG_STATE_HOME`;
  `CAPTURE_STATE_DIR` overrides it for tests). It rotates at 2 MB and keeps four older
  files. Each run starts with the versions of Capture, Python, the operating system,
  PySide6/Qt, FFmpeg, ffprobe, v4l2-ctl, arecord and stdbuf.
- **Per-session logs**: `capture.log` (FFmpeg), `decode.log` and `observer.log` in each
  session folder, as before. **Per-conversion logs**: `<name>.convert.log` beside each
  `<name>.convert.json`, kept even when the conversion fails and its output is removed.
- **Unhandled exceptions** on any thread are logged, saved as
  `~/.local/state/capture/crashes/crash-<time>.txt` with a traceback and versions, and shown
  in a dialog with a **Copy technical details** button. An unexpected error on the recorder
  thread also releases the window instead of leaving it in "recording". Hard crashes
  (segmentation faults) are traced to `logs/fault.log` by Python's faulthandler.
- **Copy technical details** (Record tab after a problem, and the Diagnostics menu) copies
  versions, the session's states, errors and the last lines of the logs.
- **Export diagnostic report** (Diagnostics menu, or `capture diagnostics --export
  report.zip [SESSION...]`) writes a zip of text only: versions, application logs, crash
  reports and each session's metadata and logs. Video, audio and hash evidence are listed by
  size and never copied. An existing file is never overwritten.

## GUI test coverage

`tests/gui/` drives the real window offscreen (`QT_QPA_PLATFORM=offscreen`) with private
settings and a private log folder. Recording tests use the Record tab's "Test signal"
source, which runs the engine's generated PAL signal through the same recorder, observer,
audit and checks as a tape. They prove the window's behaviour; they never count as hardware
verification.

| Workflow | Test file |
| --- | --- |
| Start-up, Diagnostics menu, crash dialog | `test_window_diagnostics.py` |
| Source selection, start, stop, timer, early stop, close while recording, post-capture checks, failed checks, missing FFmpeg, missing device, bad folder | `test_recording.py` |
| Library discovery, damaged metadata | `test_library.py`, `test_library_tab.py` |
| Re-check reminder, starting Capture a second time | `test_recheck_reminder.py`, `test_single_instance.py` |
| Edit, Queue and Calibrate tabs | `test_edit_tab.py`, `test_queue_tab.py`, `test_queue_batch_steps.py`, `test_calibrate_tab.py` |
| Conversion queue: create, complete, cancel, fail, invalid settings, damaged saved settings | `test_conversion.py` |

## Session files written today (layout 1)

`master.mkv`, `session.json`, `report.json`, `tape.json` (app only), `source.framehash`,
`decoded.framehash`, `packets.jsonl`, `audio-clock.txt`, `master-metadata.json`,
`capture.log`, `decode.log`, `observer.log`, optional `review/`, and conversions next to the
master with a `<name>.convert.json` recipe. These folders must keep loading in every later
version; they are read in place and never migrated destructively.

## Verification environments

| Where | What it proves | How it is reported |
| --- | --- | --- |
| Cloud (CI, Fedora container) | Logic, generated-signal capture path, offscreen GUI | pass / fail |
| Local hardware (USB-Live2) | Device access, real capture, shutdown controls | `hardware` marker, PENDING in CI |
| Real VHS | Field order, physical sync, tape behaviour | `vhs` marker, PENDING until a tape is tested |

## Test baseline

At ae43552 the suite had 47 tests (33 before the app was added). In the cloud development
container (Ubuntu, FFmpeg 6.1, which lacks `-readrate_catchup`) 38 pass and 9 that run
FFmpeg cannot run; the Fedora CI container is the reference environment for all 47.
