# RPM package for Capture on Fedora.
#
# Build with packaging/build-rpm.sh, which supplies the version from
# src/capture/__init__.py and a source archive made from the current commit.
#
# What this package promises:
#   * It installs program files only (under /usr). It never creates, moves or deletes
#     anything in a home folder, so recordings (~/Videos/Capture or wherever the person
#     chose) and settings (~/.config/capture) survive upgrades and removal untouched.
#   * It has no install, upgrade or removal scripts at all.

%{!?capture_version: %global capture_version 0.0.0}
%{!?capture_pyversion: %global capture_pyversion %{capture_version}}
%{!?capture_release: %global capture_release 1}
%global app_id io.github.bigbenkenobi.Capture

Name:           capture-vhs
Version:        %{capture_version}
Release:        %{capture_release}%{?dist}
Summary:        Analogue video digitisation, preservation and tape management

# The project licence has not been chosen yet (plan section 6.6, docs/licensing.md).
# Until it is, this package is for the owner's own machines and must not be redistributed.
License:        LicenseRef-Capture-Unreleased
URL:            https://github.com/BigBenKenobi/Capture
Source0:        capture-vhs-%{capture_pyversion}.tar.gz

BuildArch:      noarch

# Listed by hand rather than generated, so a plain rpmbuild works without a second pass.
BuildRequires:  python3-devel
BuildRequires:  python3-pip
BuildRequires:  python3-setuptools
BuildRequires:  python3-wheel
BuildRequires:  python3-numpy
BuildRequires:  desktop-file-utils
BuildRequires:  appstream

# The Python dependency on NumPy is generated from pyproject.toml. PySide6 is an optional
# extra there (so the command-line tools work without it) but the desktop app needs it.
Requires:       python3-pyside6
# Either Fedora's ffmpeg-free or the full FFmpeg from RPM Fusion; both provide these.
Requires:       /usr/bin/ffmpeg
Requires:       /usr/bin/ffprobe
# stdbuf, for the live master observer.
Requires:       coreutils
# v4l2-ctl and arecord, for finding and inspecting the capture device.
Requires:       v4l-utils
Requires:       alsa-utils
Requires:       hicolor-icon-theme
# Desktop notifications and their optional sound.
Recommends:     libnotify
Recommends:     sound-theme-freedesktop

%description
Capture records analogue video (VHS and similar) through a Hauppauge USB-Live2
into lossless preservation masters (FFV1 video and PCM audio in Matroska),
proves that what was saved matches what was captured, and keeps checksums,
backups, tape details and viewing copies organised.

Recordings and settings live in your home folder and are never touched by
installing, upgrading or removing this package.


%prep
%autosetup -n capture-vhs-%{capture_pyversion}


%build
%pyproject_wheel


%install
%pyproject_install
%pyproject_save_files capture

install -D -m 0644 packaging/%{app_id}.desktop \
    %{buildroot}%{_datadir}/applications/%{app_id}.desktop
install -D -m 0644 packaging/%{app_id}.metainfo.xml \
    %{buildroot}%{_metainfodir}/%{app_id}.metainfo.xml
install -D -m 0644 src/capture/resources/capture.svg \
    %{buildroot}%{_datadir}/icons/hicolor/scalable/apps/%{app_id}.svg


%check
desktop-file-validate %{buildroot}%{_datadir}/applications/%{app_id}.desktop
appstreamcli validate --no-net %{buildroot}%{_metainfodir}/%{app_id}.metainfo.xml
# The installed copy starts and reports the version it was built as.
test "$(%{py3_test_envvars} %{python3} -m capture --version)" = "capture %{capture_pyversion}"
# Everything except the window imports without PySide6 or FFmpeg present.
%pyproject_check_import -e 'capture.ui*' -e 'capture.editing.editor' -e 'capture.engine*'


%files -f %{pyproject_files}
%doc README.md CHANGELOG.md docs/licensing.md
%{_bindir}/capture
%{_datadir}/applications/%{app_id}.desktop
%{_metainfodir}/%{app_id}.metainfo.xml
%{_datadir}/icons/hicolor/scalable/apps/%{app_id}.svg


%changelog
* Tue Dec 22 2026 Capture project - %{capture_version}-%{capture_release}
- See CHANGELOG.md, installed in the package documentation folder.
