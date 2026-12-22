"""SHA-256 session manifests in the format ``sha256sum -c`` understands.

The manifest lists the files that must never change once a recording is
complete: the preservation master(s) and the evidence written while capturing.
Files the application legitimately rewrites later (tape notes, reports, edits,
derivatives) are deliberately left out, so a changed entry always means
modification or corruption.

An entry is never recalculated. Running generation again only adds files that
are not listed yet, such as a later recording part.
"""

import re
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath

from . import history
from ._io import atomic_write_bytes, hash_file, utc_now

MANIFEST_NAME = "manifest.sha256"
MASTER_PATTERN = "master*.mkv"
# Written only while recording; later verification passes never rewrite these.
CAPTURE_EVIDENCE = ("source.framehash", "packets.jsonl", "audio-clock.txt", "capture.log")
EVIDENCE_DIRECTORY = "evidence"

_LINE = re.compile(r"(\\?)([0-9a-fA-F]{64}) [ *](.+)")


class ManifestError(ValueError):
    """The manifest file exists but cannot be trusted as written."""


class ManifestMissing(FileNotFoundError):
    """The session has no checksum manifest yet."""


class NoMasters(FileNotFoundError):
    """The folder holds no preservation master to protect."""


def role_of(path):
    """``"master"`` for a preservation master in the session root, else ``"evidence"``."""
    path = PurePosixPath(path)
    return "master" if len(path.parts) == 1 and fnmatch(path.name, MASTER_PATTERN) else "evidence"


def _check_path(name):
    path = PurePosixPath(name)
    if not name or path.is_absolute() or ".." in path.parts or name != str(path):
        raise ManifestError(f"Manifest path is not a plain relative path: {name!r}")
    return name


def parse_manifest(text):
    """Return ``{relative path: sha256}``; reject anything malformed or duplicated."""
    entries = {}
    for number, line in enumerate(text.split("\n"), 1):
        if not line:
            continue
        match = _LINE.fullmatch(line)
        if not match:
            raise ManifestError(f"Manifest line {number} is not a SHA-256 entry")
        escaped, digest, name = match.groups()
        if escaped:  # GNU coreutils escaping for names holding backslashes or line breaks.
            name = re.sub(r"\\(.)", lambda m: {"n": "\n", "r": "\r"}.get(m.group(1), m.group(1)), name)
        if _check_path(name) in entries:
            raise ManifestError(f"Manifest lists {name!r} more than once")
        entries[name] = digest.lower()
    return entries


def format_manifest(entries):
    lines = []
    for name in sorted(entries):
        _check_path(name)
        escaped = name.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r")
        marker = "\\" if escaped != name else ""
        lines.append(f"{marker}{entries[name]}  {escaped}\n")
    return "".join(lines)


def read_manifest(session):
    path = Path(session) / MANIFEST_NAME
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ManifestMissing(f"No checksum manifest in {session}") from None
    except UnicodeDecodeError as error:
        raise ManifestError(f"{path} is not valid text: {error}") from None
    entries = parse_manifest(text)
    if not entries:
        raise ManifestError(f"{path} is empty")
    return entries


def protected_files(session, extra=()):
    """Relative paths of the files a manifest should cover, masters first."""
    session = Path(session)
    masters = sorted(p.name for p in session.glob(MASTER_PATTERN) if p.is_file() and not p.is_symlink())
    evidence = []
    for name in CAPTURE_EVIDENCE:
        for relative in (name, f"{EVIDENCE_DIRECTORY}/{name}"):
            candidate = session / relative
            if candidate.is_file() and not candidate.is_symlink():
                evidence.append(relative)
    for relative in extra:
        relative = _check_path(PurePosixPath(relative).as_posix())
        if not (session / relative).is_file():
            raise FileNotFoundError(f"{relative} is not a file in {session}")
        if relative not in masters and relative not in evidence:
            evidence.append(relative)
    return masters + evidence


@dataclass
class ManifestResult:
    path: Path
    added: dict = field(default_factory=dict)
    existing: dict = field(default_factory=dict)

    @property
    def entries(self):
        return {**self.existing, **self.added}


def generate_manifest(session, extra=(), on_bytes=None, cancelled=None, record=True):
    """Checksum a completed session's masters and capture evidence.

    Existing entries are kept exactly as they are; only files not yet listed
    are hashed and added. Raises :class:`NoMasters` when there is nothing to
    protect and ``FileChanged`` if a file is still being written.
    """
    session = Path(session)
    try:
        existing = read_manifest(session)
    except ManifestMissing:
        existing = {}
    wanted = protected_files(session, extra)
    if not any(role_of(name) == "master" for name in [*wanted, *existing]):
        raise NoMasters(f"No preservation master ({MASTER_PATTERN}) in {session}")
    result = ManifestResult(session / MANIFEST_NAME, existing=existing)
    sizes = {}
    for name in wanted:
        if name not in existing:
            result.added[name], sizes[name] = hash_file(session / name, on_bytes, cancelled)
    if result.added:
        atomic_write_bytes(result.path, format_manifest(result.entries).encode("utf-8"))
        if record:
            history.try_append(
                session,
                {
                    "kind": "generate",
                    "at": utc_now(),
                    "location": str(session.resolve()),
                    "result": "passed",
                    "files": [
                        {"path": name, "role": role_of(name), "sha256": digest, "size": sizes[name]}
                        for name, digest in result.added.items()
                    ],
                },
            )
    return result
