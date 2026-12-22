# Licensing and distribution review

Status: review complete, project licence **not yet chosen** (plan section 6.6). This is an
engineering review of what Capture uses and what each licence asks for. It is not legal
advice.

## Where things stand

- The GitHub repository is public and has no licence file. With no licence, other people may
  read the code but have no permission to use, change or share it. That is a safe default,
  but it also means nobody else can legally package or contribute to Capture.
- The RPM is tagged `LicenseRef-Capture-Unreleased` until a licence is chosen. It is built
  for the owner's own machines and is not to be redistributed in that state.
- The repository and the RPM contain only Capture's own source, its three small icons and
  its documents. No third-party source code, fonts, sounds or media are copied in. (The
  icons were drawn for the project; if any came from an icon set, its licence needs adding
  here.)

## Distribution model

Capture is distributed as a small `noarch` RPM that contains only Capture's own Python code,
its icon and its desktop entry. Everything else is a separate Fedora package that `dnf`
installs alongside it. Capture **does not bundle, statically link or modify** any of its
dependencies. This matters, because most licence obligations attach to distributing a work,
and the RPM distributes none of these works.

## What Capture depends on

| Component | How Capture uses it | Licence (upstream) | What that asks of Capture |
|---|---|---|---|
| Python 3 | Runs the application | PSF-2.0 | Nothing for a program that runs on it |
| PySide6 (Qt for Python) and Qt 6 | Imported for the window | LGPL-3.0-only, or GPL, or commercial | See "Qt and PySide6" below |
| NumPy | Imported for calibration measurements | BSD-3-Clause | Nothing while it is not bundled; keep its notice if it ever is |
| FFmpeg and ffprobe | Run as separate programs | LGPL-2.1-or-later; GPL when built with GPL parts such as x264 and x265 | See "FFmpeg" below |
| v4l-utils (`v4l2-ctl`) | Run as a separate program | GPL-2.0-or-later (tools), LGPL-2.1-or-later (libraries) | Nothing; it is not linked or bundled |
| alsa-utils (`arecord`) | Run as a separate program | GPL-2.0-or-later | Nothing; it is not linked or bundled |
| coreutils (`stdbuf`) | Run as a separate program | GPL-3.0-or-later | Nothing; it is not linked or bundled |
| libnotify (`notify-send`), optional | Run as a separate program | LGPL-2.1-or-later | Nothing |
| sound-theme-freedesktop, optional | A sound file is played from the system | Mixed free licences (CC-BY, CC-BY-SA, GPL) | Nothing; the sounds are not copied into Capture |
| setuptools, wheel, pip | Build time only | MIT | Nothing |
| pytest, ruff, mypy | Development only | MIT | Nothing |

The Package workflow prints the licence tag of every installed dependency from Fedora's own
package data on each build (the `dependency-licences` build artifact),
so this table can be checked against what Fedora actually ships.

### Qt and PySide6

Capture imports PySide6, which is offered under the LGPL version 3 (or the GPL, or a
commercial licence). Using an LGPL library from a separately installed system package is
compatible with any project licence, open or closed, because the person can replace the
library freely. The obligations are light and already met by the RPM model: do not prevent
replacing Qt, and say that Qt is used. The app's About box should carry that notice; this is
tracked with the interface polish work.

Capture imports only QtCore, QtGui and QtWidgets (plus QtSvg for icons where needed), all of
which are available under the LGPL. It uses none of the Qt add-on modules that are offered
under the GPL only.

### FFmpeg

Capture starts `ffmpeg` and `ffprobe` as separate programs and talks to them through files
and pipes. It does not link to FFmpeg's libraries. Running a separate program is ordinary
use and places no condition on Capture's own licence, whichever FFmpeg build is installed.

Two FFmpeg builds matter on Fedora:

- **`ffmpeg-free`** (Fedora). LGPL build without patent-encumbered encoders. It has
  everything recording needs (FFV1, PCM, Matroska). It has no x264 or x265 encoder, so the
  Convert tab's H.264 and H.265 presets are unavailable; first-run setup explains this.
- **`ffmpeg`** (RPM Fusion). Built with GPL parts, including x264 and x265. The person
  installs it by choice. Capture works with either and the RPM requires only "something that
  provides `/usr/bin/ffmpeg`".

If Capture ever ships FFmpeg itself (for example inside a Flatpak), the distributor of that
bundle takes on FFmpeg's obligations: include its licence text, offer the exact
corresponding source, and, for a GPL build, license the bundle compatibly. H.264 and H.265
also carry patent licensing questions in some countries, which is the reason Fedora leaves
those encoders out. This is one of the reasons Flatpak is deferred (see `docs/packaging.md`).

### Optional restoration dependencies

QTGMC deinterlacing through VapourSynth is planned as an optional, separately installed
feature (plan section 5.2). Capture will run it as a separate process and will not ship it.

| Component | Licence | Note |
|---|---|---|
| VapourSynth | LGPL-2.1-or-later | Separate install |
| havsfunc / QTGMC script | Collection of scripts under mixed terms; QTGMC's own lineage is GPL-compatible | Not copied into Capture |
| MVTools for VapourSynth | GPL-2.0-or-later | Plugin, separate install |
| znedi3, EEDI3, fmtconv and similar plugins | GPL-2.0-or-later or more permissive | Plugins, separate install |

Because several of these are GPL, they must stay optional and separately installed unless
Capture itself is GPL-licensed. Copying any of their code into Capture would require a
GPL-compatible project licence. The exact plugin list is confirmed when the restoration
work lands.

## Choosing the project licence

| Option | Effect | Fits Capture? |
|---|---|---|
| GPL-3.0-or-later | Anyone may use, change and share it; shared versions must stay open | Recommended. Compatible with every dependency above, including optional GPL plugins if they were ever integrated more closely, and accepted by Fedora and COPR |
| MIT (or BSD, Apache-2.0) | Anyone may use it for anything, including closed products | Also compatible with the current design. Would not allow copying GPL code into Capture later |
| No licence | All rights reserved | Fine while the app is personal, but blocks COPR, Fedora and outside contributions |

Notes:

- While there is a single author, the licence can be changed later. Once outside
  contributions are accepted, changing it needs every contributor's agreement.
- COPR only hosts software under a free licence, so COPR distribution waits for this choice.
- The AppStream metadata file itself is under CC0-1.0, which is the usual choice for that
  file and says nothing about the application's licence.

## When the licence is chosen

1. Add the `LICENSE` file and `license = "<SPDX identifier>"` in `pyproject.toml`.
2. Set `License:` in `packaging/capture-vhs.spec`, add `%license LICENSE`, and set
   `<project_license>` in the metainfo file.
3. Add the licence and the Qt notice to the About box.
4. Remove the "not chosen" notes from this document and the README.
