"""Packaging helpers: version spelling, release notes and tag checks."""

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("release_tools", ROOT / "packaging" / "release_tools.py")
release_tools = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release_tools)

CHANGELOG = """# Changelog

## Unreleased (0.3.0)

### Added
- Recovery.

## 0.2.0 - 2026-12-22

### Added
- Packaging.

## 0.1.0

- First version.
"""


@pytest.mark.parametrize(
    ("python", "rpm"),
    [
        ("0.2.0", "0.2.0"),
        ("0.2.0.dev0", "0.2.0~dev0"),
        ("0.9.0rc1", "0.9.0~rc1"),
        ("1.0.0b2", "1.0.0~b2"),
        ("1.0.0.post1", "1.0.0^post1"),
        ("1.0", "1.0"),
    ],
)
def test_rpm_version(python, rpm):
    assert release_tools.rpm_version(python) == rpm


@pytest.mark.parametrize("bad", ["", "v1.0", "1.0-1", "1.0+local", "latest"])
def test_rpm_version_refuses_what_it_does_not_understand(bad):
    with pytest.raises(ValueError):
        release_tools.rpm_version(bad)


def test_release_notes_for_each_heading_style():
    assert release_tools.release_notes(CHANGELOG, "0.2.0") == "### Added\n- Packaging.\n"
    assert release_tools.release_notes(CHANGELOG, "0.3.0") == "### Added\n- Recovery.\n"
    assert release_tools.release_notes(CHANGELOG, "0.1.0") == "- First version.\n"


def test_release_notes_missing_or_empty_section():
    with pytest.raises(ValueError):
        release_tools.release_notes(CHANGELOG, "0.2")
    with pytest.raises(ValueError):
        release_tools.release_notes("## 0.5.0\n\n## 0.4.0\n- x\n", "0.5.0")


def test_tag_must_match_a_release_version():
    release_tools.check_tag("v0.9.0", "0.9.0")
    release_tools.check_tag("v0.9.0rc1", "0.9.0rc1")
    for tag, version in (("0.9.0", "0.9.0"), ("v0.9.1", "0.9.0"), ("v0.9.0.dev0", "0.9.0.dev0")):
        with pytest.raises(ValueError):
            release_tools.check_tag(tag, version)


def test_the_real_changelog_has_notes_for_the_current_version():
    import capture

    version = capture.__version__.split(".dev")[0]
    assert release_tools.release_notes((ROOT / "CHANGELOG.md").read_text(), version)


def test_package_files_agree_with_each_other():
    app_id = "io.github.bigbenkenobi.Capture"
    desktop = (ROOT / "packaging" / f"{app_id}.desktop").read_text()
    metainfo = (ROOT / "packaging" / f"{app_id}.metainfo.xml").read_text()
    spec_text = (ROOT / "packaging" / "capture-vhs.spec").read_text()
    assert f"Icon={app_id}" in desktop and "Exec=capture" in desktop
    assert f"<id>{app_id}</id>" in metainfo and f"{app_id}.desktop" in metainfo
    assert f"%global app_id {app_id}" in spec_text
    licence = "GPL-3.0-or-later"
    assert f"License:        {licence}" in spec_text
    assert f"<project_license>{licence}</project_license>" in metainfo
    assert f'license = "{licence}"' in (ROOT / "pyproject.toml").read_text()
    assert (ROOT / "LICENSE").read_text().startswith("GNU GENERAL PUBLIC LICENSE\nVersion 3")
    # Recordings and settings must survive upgrades and removal: no scriptlets, ever.
    for scriptlet in ("%pre", "%post", "%preun", "%postun", "%pretrans", "%posttrans", "%triggerin"):
        assert not any(line.split()[:1] == [scriptlet] for line in spec_text.splitlines()), scriptlet
