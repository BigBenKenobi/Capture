<p align="center">
  <img src="docs/assets/capture-overview.svg" width="100%" alt="Capture: record a lossless master from tape. Fedora, FFmpeg, PAL composite.">
</p>

# Capture

[![CI](https://github.com/BigBenKenobi/Capture/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/BigBenKenobi/Capture/actions/workflows/ci.yml)
[![Licence: GPL-3.0-or-later](https://img.shields.io/badge/licence-GPL--3.0--or--later-blue)](LICENSE)

Capture is a Fedora Linux desktop app for people digitising PAL video tapes. It records one lossless master from a
Hauppauge USB-Live2, checks that what was saved is what the device delivered, and never changes that master afterwards.
Every clip, restored copy and viewing copy is made from it.

**[Get started](#quick-start)** · [User guide](docs/guide/README.md) · [Supported hardware](docs/guide/supported-hardware.md) · [Known limitations](docs/guide/known-limitations.md)

> [!IMPORTANT]
> Capture is a pre-release and **not yet proven on real tapes**. So far it has made one five-minute recording from a VHS
> tape, with every frame present. Sound sync, the end of a tape and full-length tapes are still to be tested. Keep your
> tapes, and watch the results.

<p align="center">
  <img src="docs/assets/app-record.png" width="49%" alt="Record tab while recording: live picture, sound meters, tape name, stop timer, and a status panel showing no missing frames">
  <img src="docs/assets/app-convert.png" width="49%" alt="Convert tab: before and after pictures, the conversion queue, and the settings for an H.264 viewing copy">
  <img src="docs/assets/app-library.png" width="49%" alt="Library tab: two recordings that passed their checks, with a form for the selected tape's details">
  <img src="docs/assets/app-edit.png" width="49%" alt="Edit tab: a programme marked out on the timeline of a recording">
</p>
<p align="center"><sub>The Record, Convert, Library and Edit tabs, using the built-in test signal instead of a tape.</sub></p>

## What it does

| Tab | Use it to |
| --- | --- |
| **Record** | Watch the picture and sound levels, then record a lossless FFV1 and PCM master. Stop by hand, on a timer or at the end of the tape. The master is checked in the background afterwards |
| **Convert** | Make H.264, H.265, AV1 or lossless copies, with optional restoration and a before/after preview |
| **Library** | Find, describe and check recordings, and make verified backups |
| **Edit** | Mark programmes, trim and split, then export without changing the master |
| **Queue** | Run backups and viewing copies for several tapes in one go |
| **Calibrate** | Measure field order and audio sync, and review a timeline of dropouts and silence |

If a recording is cut short by a crash, an unplugged device or a full disk, Capture keeps what was recorded and marks it
as interrupted. See [recovering a recording](docs/guide/recovery.md).

## Quick start

You need Fedora Linux (built and tested on Fedora 45). A USB-Live2 is needed to record tapes, but not to try the app.
There is no packaged release yet, so run Capture from a copy of this repository:

```sh
sudo dnf install git python3-pip python3-pyside6 python3-numpy ffmpeg-free v4l-utils alsa-utils
git clone https://github.com/BigBenKenobi/Capture.git
cd Capture
python3 -m venv --system-site-packages .venv
source .venv/bin/activate
python -m pip install -e .
capture
```

The virtual environment uses Fedora’s PySide6 and NumPy packages. In a new terminal, run `source .venv/bin/activate` from the Capture directory before starting `capture` or running the development checks.

If you already have RPM Fusion's `ffmpeg`, leave `ffmpeg-free` out of the first command.

The first start opens a window that checks your computer and explains anything that needs fixing. To try everything without
a capture device, set **Source** on the Record tab to **Test signal (no hardware)**, press **Record**, then **Stop**. The
Record tab reports when the finished master has passed its check.

Next, read [your first recording](docs/guide/first-recording.md). To install Capture as a Fedora package, see
[building the RPM](docs/packaging.md#building).

## Command line

| Command | What it does |
| --- | --- |
| `capture` | Open the app |
| `capture setup-check` | Check that this computer is ready to record |
| `capture record --help` | Record without the app |
| `capture archive --help` | Checksums and verified backups |
| `capture diagnostics` | Print technical details for a problem report |

`capture --help` lists the rest.

## Development

```sh
python -m pip install -e ".[dev]"
python3 -m pytest
ruff check . && ruff format --check . && mypy
```

Tests that need a capture device or a tape are reported as **PENDING** unless you ask for them with `--hardware` or
`--vhs`. GitHub Actions runs everything else in a Fedora 45 container on every pull request.

- [Architecture](docs/architecture.md): how the code is laid out, and the rules it keeps
- [Hardware verification](docs/hardware-verification.md): what the recorder's checks prove, and the test checklist
- [Reliability](docs/reliability.md), [calibration](docs/calibration.md), [archival integrity](docs/archival-integrity.md),
  [restoration and export](docs/restoration-and-export.md), [library and editing](docs/tape-library-and-editing.md),
  [settings and setup](docs/settings-and-setup.md): engineering notes for each area
- [Packaging and releases](docs/packaging.md), and the [changelog](CHANGELOG.md)

## Licence

Capture is free software under the GNU General Public License, version 3 or (at your option) any later version. See
[LICENSE](LICENSE), and [docs/licensing.md](docs/licensing.md) for the licences of everything it depends on.
