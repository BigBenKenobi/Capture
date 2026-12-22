# Licensing and distribution review

Status: review complete. Capture is licensed under the **GNU General Public License,
version 3 or (at your option) any later version** (`GPL-3.0-or-later`), chosen by the project
owner on 22 December 2026. This is an engineering review of what Capture uses and what each
licence asks for. It is not legal advice.

## Where things stand

- The full licence text is in `LICENSE`. `pyproject.toml`, the RPM and the software-centre
  metadata all carry the same `GPL-3.0-or-later` tag, and the RPM installs the licence text.
- Anyone may use, study, change and share Capture. Anyone who shares it, changed or not,
  must pass on the same freedoms and make the source available.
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
| PySide6 (Qt for Python) and Qt 6 | Imported for the window | LGPL-3.0-only, or GPL-3.0-only with the Qt exception, or commercial | See "Qt and PySide6" below |
| NumPy | Imported for calibration measurements | BSD-3-Clause | Nothing while it is not bundled; keep its notice if it ever is |
| FFmpeg and ffprobe | Run as separate programs | LGPL-2.1-or-later upstream; GPL when built with GPL parts. Fedora's `ffmpeg-free` is tagged GPL-3.0-or-later | See "FFmpeg" below |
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
compatible with Capture's GPL licence, because the person can replace the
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

- **`ffmpeg-free`** (Fedora). Built without patent-encumbered encoders; Fedora tags the
  package `GPL-3.0-or-later` (checked in the Package workflow on 22 December 2026). It has
  everything recording needs (FFV1, PCM, Matroska). It has no x264 or x265 encoder, so the
  Convert tab's H.264 presets use OpenH264 and its H.265 presets are unavailable; first-run
  setup explains this.
- **`libavcodec-freeworld`** or **`ffmpeg`** (RPM Fusion). Built with GPL parts, including
  x264 and x265. The person installs either by choice. Capture works with either and the RPM requires only "something that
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

Several of these are GPL. Capture's own GPL-3.0-or-later licence is compatible with them, so
closer integration later is possible; they still stay optional and separately installed. The exact plugin list is confirmed when the restoration
work lands.

## Why GPL-3.0-or-later

| Option considered | Effect | Outcome |
|---|---|---|
| GPL-3.0-or-later | Anyone may use, change and share it; shared versions must stay open | **Chosen.** Compatible with every dependency above, including the optional GPL plugins if they are ever integrated more closely, and accepted by Fedora and COPR |
| MIT (or BSD, Apache-2.0) | Anyone may use it for anything, including closed products | Compatible with the current design, but would not allow copying GPL code into Capture later |
| No licence | All rights reserved | Would block COPR, Fedora and outside contributions |

Notes:

- While there is a single author, the licence can still be changed. Once outside
  contributions are accepted, changing it needs every contributor's agreement.
- COPR only hosts software under a free licence. That condition is now met
  (`docs/packaging.md`).
- The AppStream metadata file itself is under CC0-1.0, which is the usual choice for that
  file and says nothing about the application's licence.

The licence, the warranty disclaimer and the Qt notice are shown in the app under
**Diagnostics > About Capture**.

## Still to do

- [ ] Confirm the exact optional restoration plugin list when that work lands.
