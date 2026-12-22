# Milestone 1 status: engineering foundation (v0.2)

Updated 22 December 2026. Each item says what exists and how it was verified.
"Cloud" means the automated Fedora 45 CI run (FFmpeg 9.0.3, PySide6 6.12.1, offscreen Qt).
Nothing on this page is hardware or VHS verification; those remain on the checklist in the
[hardware checklist](hardware-verification.md) and are reported as PENDING by the test suite.

## 1.1 Package architecture

| Item | Status | Evidence |
| --- | --- | --- |
| Installable Python package | Done | `pip install -e .` in CI |
| pyproject.toml | Done | repository root |
| Application versioning | Done | `capture.__version__`, `capture --version` |
| `capture` launch command | Done | CI runs `capture --version`, `capture check-ffmpeg`, `capture preview-check` |
| Responsibilities separated into modules | Done for the foundation | `docs/architecture.md`; the engine is deliberately kept as two modules |
| No dependence on `examples/` | Done | `examples/*.py` are launchers only |
| Existing sessions stay compatible | Done | legacy-session tests in `tests/unit/test_metadata_session.py`, `tests/gui/test_library.py` |
| Existing command-line functionality | Done | the original 47 tests run through `examples/hardware_capture.py` |
| Architecture documented | Done | `docs/architecture.md` |

## 1.2 Continuous integration

| Item | Status | Evidence |
| --- | --- | --- |
| GitHub Actions | Done | `.github/workflows/ci.yml`, runs on every push and pull request |
| Reproducible Fedora environment | Done | `quay.io/fedora/fedora:45`; package versions are recorded in each run's `environment.txt` |
| FFmpeg version and feature validation | Done | `capture check-ffmpeg` step |
| PySide6 and test dependencies | Done | `python3-pyside6`, `python3-pytest` from Fedora |
| All existing supported tests | Done | 47 baseline tests pass in CI |
| Offscreen Qt GUI tests | Done | `tests/gui/` |
| Synthetic preview verification | Done | `capture preview-check` step |
| Linting | Done | `ruff check` |
| Formatting checks | Done | `ruff format --check` (the moved engine files are exempt, by design) |
| Incremental type checking | Started | mypy on `app`, `settings`, `metadata`, `recording`, `diagnostics` |
| Logs and artifacts kept on failure | Done | `ci-diagnostics-*` artifact |
| Hardware tests separated | Done | `hardware` / `vhs` markers, listed as PENDING |

## 1.3 Automated GUI coverage

All fifteen workflows have offscreen tests; see the table in `docs/architecture.md`.
Recording tests use the built-in test signal, so they verify the window and the recording
path on generated input only. **Pending on hardware:** Stop button and window close with the
USB-Live2 (checklist in `docs/hardware-verification.md`).

## 1.4 Logging and diagnostics

Persistent rotating application log, per-session capture logs, per-conversion logs,
unhandled-exception and crash reports, Copy technical details, Export diagnostic report and
version recording are implemented and covered by `tests/unit/test_diagnostics.py` and
`tests/gui/test_window_diagnostics.py`.

## 1.5 Metadata and session architecture

Schema versions for session, tape, verification report and conversion recipe; atomic
writes; backward-compatible loading; in-memory migrations; graceful handling of missing or
damaged metadata. Covered by `tests/unit/test_metadata_*.py`. The fuller tape metadata
fields and the versioned folder layout belong to Milestone 4.

## 1.6 Recording state model

Recording, integrity, signal quality, physical sync and archive states are stored
separately with a history. An early stop keeps "stopped early" and can pass integrity; an
interrupted recording can only become "recovered". Covered by
`tests/unit/test_metadata_states.py`, `tests/integration/test_session_state.py` and
`tests/gui/test_recording.py`. Signal quality is only set to "warnings" from the existing
report today; richer signal assessment belongs to Milestone 2.

## Acceptance criteria

| Criterion | Status |
| --- | --- |
| Application installs and launches | Verified in the cloud. On the workstation: pending a first `pip install -e .` and launch |
| Existing supported tests pass | Verified in the cloud (47 of 47) |
| Existing recording behaviour preserved | Engine capture command, timing and audit code unchanged; baseline tests pass. Hardware re-run pending |
| Existing capture sessions remain accessible | Verified with generated legacy-format folders. Pending a look at the real sessions on the workstation |
| CI runs on every change | Verified |
| Core GUI workflows have automated coverage | Verified in the cloud |
| Failures produce useful diagnostics | Verified in the cloud |
| No unexplained regression in capture integrity or timing | No regression in the generated-signal tests. A hardware capture with this version is pending |
