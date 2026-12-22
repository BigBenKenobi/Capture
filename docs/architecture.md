# Capture architecture

Status: Milestone 1 (engineering foundation) in progress. This document describes what is
on `main`; it is updated with each change.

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
        main_window.py        Record and Library tabs, theme, main()
        convert_tab.py        Convert tab and its FFmpeg command builders
    settings/           paths and, later, user settings
    metadata/           versioned schemas, atomic writes, state model (Milestone 1.5 / 1.6)
    devices/ recording/ verification/ recovery/ conversion/ restoration/
    library/ archive/   homes for the later milestones; empty packages until then
    resources/          icons used by the window
examples/               thin launchers kept so the earlier commands still work
tests/
    unit/               fast, no FFmpeg needed
    integration/        run FFmpeg on generated input (skipped when FFmpeg is absent)
    gui/                offscreen Qt tests
    recovery/           interrupted-session and fault-injection tests
    hardware/           marked `hardware`; PENDING unless run with --hardware
    fixtures/
```

## Rules that the layout enforces

1. **The engine is preserved.** `engine/preview_check.py` and `engine/hardware_capture.py`
   are the scripts that produced the hardware evidence in the README. They were moved, not
   rewritten: the only edits are import paths and the icon path. Lint and format rules do
   not reformat them (see the per-file settings in `pyproject.toml`). Changes to them need a
   documented reason and a regression test first.
2. **Dependencies point inward.** `ui` may import `engine` and every other package.
   `engine`, `metadata`, `settings` and the feature packages never import `ui` or PySide6
   at module import time, so they can be used and tested without a display.
   (`engine` opens its small verification window lazily, inside functions.)
3. **Standard library first.** The package has no mandatory Python dependencies. PySide6 is
   needed only for the window. FFmpeg, ffprobe, `stdbuf`, `v4l2-ctl` and `arecord` are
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
