"""Where each file of a recording session lives.

Layout version 2 is the folder structure in the development plan::

    Tape-001/
        master.mkv  tape.json  session.json  report.json
        manifest.sha256  capture.log
        evidence/     source.framehash decoded.framehash packets.jsonl
                      master-metadata.json audio-clock.json signal-events.json
        edits/        programme-01.json ...
        derivatives/  programme-01.mp4 ...
        previews/     thumbnail.jpg contact-sheet.jpg
        reports/      verification-history.json recovery-history.json
                      conversion-history.json

Layout version 1 is what the app wrote before: every file flat in the session
folder, with viewing copies next to the master.  Version 1 folders are read
in place and are never moved or rewritten by this module.

``SessionPaths.find(name)`` returns the file wherever it already exists (the
version 2 place first, then the version 1 place).  ``SessionPaths.new(name)``
returns where a file that does not exist yet should be created: the version 2
place, except for the capture evidence of a version 1 session, which stays
flat so one session never has its evidence split over two places.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

LAYOUT_VERSION = 2

MASTER = "master.mkv"

TOP_LEVEL = ("master.mkv", "tape.json", "session.json", "report.json", "manifest.sha256", "capture.log")

EVIDENCE = (
    "source.framehash",
    "decoded.framehash",
    "packets.jsonl",
    "master-metadata.json",
    "audio-clock.json",
    "signal-events.json",
    "observer.log",
    "decode.log",
)
PREVIEWS = ("thumbnail.jpg", "contact-sheet.jpg", "waveform.json")
REPORTS = ("verification-history.json", "recovery-history.json", "conversion-history.json")

SUBFOLDERS = ("evidence", "edits", "derivatives", "previews", "reports")

_HOME = (
    {name: "evidence" for name in EVIDENCE}
    | {name: "previews" for name in PREVIEWS}
    | {name: "reports" for name in REPORTS}
)

DERIVATIVE_SUFFIXES = (".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v")


@dataclass(frozen=True)
class SessionPaths:
    """Path resolver for one session folder, whichever layout it uses."""

    root: Path

    def __init__(self, root: Path | str):
        object.__setattr__(self, "root", Path(root))

    # ------------------------------------------------------------ top level
    @property
    def master(self) -> Path:
        return self.root / MASTER

    @property
    def tape(self) -> Path:
        return self.root / "tape.json"

    @property
    def session(self) -> Path:
        return self.root / "session.json"

    @property
    def report(self) -> Path:
        return self.root / "report.json"

    @property
    def manifest(self) -> Path:
        return self.root / "manifest.sha256"

    @property
    def capture_log(self) -> Path:
        return self.root / "capture.log"

    # ----------------------------------------------------------- subfolders
    @property
    def evidence_dir(self) -> Path:
        return self.root / "evidence"

    @property
    def edits_dir(self) -> Path:
        return self.root / "edits"

    @property
    def derivatives_dir(self) -> Path:
        return self.root / "derivatives"

    @property
    def previews_dir(self) -> Path:
        return self.root / "previews"

    @property
    def reports_dir(self) -> Path:
        return self.root / "reports"

    # ------------------------------------------------------------ resolving
    def layout_version(self) -> int:
        """2 when the session uses (or has started using) evidence/, else 1.

        A folder with no evidence files at all counts as version 2, so new
        sessions start in the new layout.
        """
        if self.evidence_dir.is_dir():
            return 2
        if any((self.root / name).exists() for name in EVIDENCE):
            return 1
        return 2

    def _candidates(self, name: str) -> tuple[Path, Path]:
        home = _HOME.get(name)
        flat = self.root / name
        return ((self.root / home / name) if home else flat, flat)

    def find(self, name: str) -> Path | None:
        """The existing file called ``name``, or None when it is nowhere."""
        for candidate in self._candidates(name):
            if candidate.exists():
                return candidate
        return None

    def new(self, name: str) -> Path:
        """Where to create ``name``.  Never returns a path that needs a migration."""
        existing = self.find(name)
        if existing is not None:
            return existing
        modern, flat = self._candidates(name)
        if name in EVIDENCE and self.layout_version() == 1:
            return flat
        return modern

    def edit(self, name: str) -> Path:
        return self.edits_dir / f"{name}.json"

    def edits(self) -> list[Path]:
        if not self.edits_dir.is_dir():
            return []
        return sorted(path for path in self.edits_dir.glob("*.json") if path.is_file())

    def derivatives(self) -> list[Path]:
        """Every viewing or restored copy: derivatives/ plus version 1 files beside the master."""
        found: list[Path] = []
        if self.derivatives_dir.is_dir():
            found += [
                p for p in self.derivatives_dir.iterdir() if p.is_file() and p.suffix.lower() in DERIVATIVE_SUFFIXES
            ]
        if self.root.is_dir():
            found += [
                p
                for p in self.root.iterdir()
                if p.is_file() and p.suffix.lower() in DERIVATIVE_SUFFIXES and p.name != MASTER
            ]
        return sorted(found)

    def is_session(self) -> bool:
        """A folder is a session when it holds a master or session metadata."""
        return self.master.exists() or self.session.exists() or self.tape.exists()


def is_master(path: Path | str) -> bool:
    """True for any path that names a preservation master.  Used as a write guard."""
    return Path(path).name == MASTER
