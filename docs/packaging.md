# Packaging and releases

Capture is packaged as a Fedora RPM. The package contains only program files. It has no
install or removal scripts and owns nothing outside `/usr`, so **recordings and settings are
never touched by installing, upgrading or removing it**.

| Kept where | What | Affected by the package? |
|---|---|---|
| `~/Videos/Capture` (or the folder chosen in Settings) | Recordings | Never |
| `~/.config/capture/settings.json` | Settings | Never |
| `~/.local/state/capture` | Logs and crash reports | Never |
| `/usr/...` | The program, launcher and icon | Installed and removed by `dnf` |

## Install, upgrade, remove

```
sudo dnf install ./capture-vhs-<version>-1.fc45.noarch.rpm     # install or upgrade
capture setup-check                                             # is this computer ready?
sudo dnf remove capture-vhs                                     # remove the program only
```

`dnf` installs the dependencies: `python3-pyside6`, `python3-numpy`, an FFmpeg
(`ffmpeg-free` unless RPM Fusion's `ffmpeg` is already installed), `v4l-utils`, `alsa-utils`
and `coreutils`. Capture then appears in the desktop's application list.

Fedora's `ffmpeg-free` records and checks perfectly. It encodes H.264 with OpenH264 (larger
files than x264) and cannot encode H.265. For x264 and x265, enable RPM Fusion and run
`sudo dnf install libavcodec-freeworld`, which adds the encoders beside the FFmpeg already
installed. (Replacing it with RPM Fusion's full build,
`sudo dnf swap ffmpeg-free ffmpeg --allowerasing`, also works.) `capture setup-check` reads
FFmpeg's real encoder list, so it reports what the installed libraries can do. With
`libavcodec-freeworld`, FFmpeg prints "WARNING: library configuration mismatch" in its
banner; that is expected and Capture does not treat it as a fault.

The package depends on the commands `/usr/bin/ffmpeg` and `/usr/bin/ffprobe`, not on a named
FFmpeg package. Whichever FFmpeg is already installed satisfies it, so installing, upgrading
or removing Capture never replaces FFmpeg or its libraries.

## Building

```
sudo dnf install git rpm-build python3-devel python3-pip python3-setuptools python3-wheel \
                 python3-numpy desktop-file-utils appstream
packaging/build-rpm.sh            # writes dist/rpm/*.rpm and SHA256SUMS
```

The build uses the committed files of the current commit (`git archive`), so uncommitted
changes are not included. The version comes from `src/capture/__init__.py`; development and
pre-release versions are spelled so that RPM orders them before the release
(`0.9.0rc1` becomes `0.9.0~rc1`).

Files:

| File | Purpose |
|---|---|
| `packaging/capture-vhs.spec` | The RPM recipe and dependency declarations |
| `packaging/io.github.bigbenkenobi.Capture.desktop` | Desktop launcher |
| `packaging/io.github.bigbenkenobi.Capture.metainfo.xml` | Software-centre description |
| `packaging/build-rpm.sh` | Reproducible build of the RPM and source RPM |
| `packaging/release_tools.py` | Version spelling, release notes and tag checks |
| `.github/workflows/package.yml` | Automated builds, install tests and releases |

### Reproducible builds

File times, the build time and the build host name are pinned to the commit, and the build
always runs in the same scratch folder (`/var/tmp/capture-rpmbuild`), because RPM records
that path inside the packages. The Package
workflow builds every commit twice and fails if the two results are not byte-for-byte
identical. `SHA256SUMS` is published with each release so a download can be checked.

## What the automated package test proves

On every change, in a clean Fedora 45 container (`.github/workflows/package.yml`):

| Check | Plan item |
|---|---|
| The RPM and source RPM build, twice, identically | Automated package builds; reproducible artifacts |
| The package has no scripts and owns nothing outside `/usr` | Preserve recordings during upgrades and removal |
| `dnf install` on a clean system resolves every dependency from Fedora alone | Clean installation test; dependency declarations |
| `capture --version`, `capture check-ffmpeg --hardware`, `capture setup-check` | Application installs and launches |
| A 10-second test recording of a generated signal passes its own verification | First-run test recording (software path) |
| The window opens offscreen; the whole test suite passes against the installed copy | Application installs and launches |
| Launcher, icon and software-centre files are installed and valid | Desktop launcher; application icon |
| Upgrade to a newer release: one copy installed, files verify, a recording and settings made beforehand are byte-identical | Upgrade test |
| Removal: no program files left; the same recording and settings are byte-identical | Uninstallation test |

### Pending on the Fedora workstation (cannot be proven in the cloud)

- [ ] PENDING: install the RPM on the real machine and start Capture from the desktop's
      application list (launcher, icon and window grouping under GNOME).
- [ ] PENDING: `capture setup-check --test-recording` with the USB-Live2 connected.
- [ ] PENDING: upgrade over a copy that has real recordings and settings, then confirm the
      Library still lists every session.
- [ ] PENDING: desktop notifications from the installed copy.

## Releases

1. Set the version in `src/capture/__init__.py` (no `.dev` suffix) and give `CHANGELOG.md` a
   section for it.
2. Merge to `main`, then tag that commit `v<version>`, for example `v0.9.0`, and push the tag.
3. The Package workflow builds, runs every test above, and publishes a GitHub release with
   the RPM, the source RPM and `SHA256SUMS`. The release notes are that version's changelog
   section. Alpha, beta and release-candidate versions are marked as pre-releases.

The release job refuses to publish if the tag does not match the version, if the version is
a development version, or if the changelog has no section for it.

## COPR: evaluated, ready to enable

COPR would give `sudo dnf copr enable ...` followed by automatic updates through the normal
system updater, built for each Fedora release. The spec file here already works with COPR's
"build from a Git repository" mode, and Capture's GPL-3.0-or-later licence meets COPR's rule
that it only hosts free software.

What remains is an account-level step for the project owner: a Fedora account, a COPR project
pointing at this repository, and a webhook so that each tag builds. Until that is set up,
tagged GitHub releases are the distribution channel, and updates are installed by
downloading the newer RPM.

## Flatpak: to be evaluated after the RPM is stable

Not started, as the plan directs. Known difficulties to evaluate then: a Flatpak would have
to bundle FFmpeg (taking on its licence obligations, see `docs/licensing.md`), and it needs
direct access to the V4L2 and ALSA capture devices from inside the sandbox
(`--device=all`), which removes much of the sandbox's value.
