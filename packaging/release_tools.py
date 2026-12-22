#!/usr/bin/python3
"""Small helpers for packaging and releases. Standard library only.

release_tools.py rpm-version 0.9.0rc1        ->  0.9.0~rc1
release_tools.py notes CHANGELOG.md 0.9.0    ->  that version's changelog section
release_tools.py check-tag v0.9.0 0.9.0      ->  exit 1 unless the tag matches the version
"""

from __future__ import annotations

import re
import sys


def rpm_version(python_version: str) -> str:
    """The RPM spelling of a Python version, ordered the way people expect.

    RPM sorts ``~`` before everything, so ``0.9.0~rc1`` is older than ``0.9.0``; without it a
    release candidate or development build would count as newer than the release.
    """
    match = re.fullmatch(r"(\d+(?:\.\d+)*)((?:a|b|rc)\d+)?(?:\.post(\d+))?(?:\.dev(\d+))?", python_version)
    if not match:
        raise ValueError(f"Not a version Capture's packaging understands: {python_version!r}")
    release, pre, post, dev = match.groups()
    result = release
    if pre:
        result += f"~{pre}"
    if post:
        result += f"^post{post}"
    if dev:
        result += f"~dev{dev}"
    return result


def release_notes(changelog: str, version: str) -> str:
    """The changelog section for ``version``: ``## 0.9.0 ...`` or ``## Unreleased (0.9.0)``."""
    heading = re.compile(r"^## .*$", re.M)
    wanted = re.compile(rf"^## (?:\[?v?{re.escape(version)}\]?(?:\s|$)|.*\({re.escape(version)}\))", re.M)
    start = wanted.search(changelog)
    if not start:
        raise ValueError(f"CHANGELOG.md has no section for version {version}.")
    line_end = changelog.find("\n", start.start())
    line_end = len(changelog) if line_end < 0 else line_end
    following = heading.search(changelog, line_end)
    body = changelog[line_end : following.start() if following else len(changelog)].strip()
    if not body:
        raise ValueError(f"The CHANGELOG.md section for version {version} is empty.")
    return body + "\n"


def check_tag(tag: str, version: str) -> None:
    if tag != f"v{version}":
        raise ValueError(
            f"Tag {tag} does not match the version in src/capture/__init__.py ({version}). "
            f"Tag the release commit as v{version}."
        )
    if re.search(r"dev\d*$", version):
        raise ValueError(f"{version} is a development version; set the release version before tagging.")


def main(argv: list[str]) -> int:
    try:
        if argv[:1] == ["rpm-version"] and len(argv) == 2:
            print(rpm_version(argv[1]))
        elif argv[:1] == ["notes"] and len(argv) == 3:
            with open(argv[1], encoding="utf-8") as handle:
                print(release_notes(handle.read(), argv[2]), end="")
        elif argv[:1] == ["check-tag"] and len(argv) == 3:
            check_tag(argv[1], argv[2])
        else:
            print(__doc__, file=sys.stderr)
            return 2
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
