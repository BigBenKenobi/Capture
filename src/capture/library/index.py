"""The library index: one record per recording session, rebuildable at any time.

The session folders and the metadata inside them are the only source of
truth.  ``<library>/.capture-library-index.json`` is just a cache that makes
rescans fast; deleting it, or calling ``LibraryIndex.rebuild()``, loses
nothing.  A session with missing or damaged metadata still gets a record (with
the problems listed) so one bad folder never hides the rest of the library.

Nothing here writes inside a session folder.
"""

from __future__ import annotations

import math
import os
import re
import shutil
import subprocess
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from pathlib import Path
from typing import Any

from capture.library._io import atomic_write_json, read_json_checked
from capture.library.layout import SessionPaths
from capture.metadata.tape import TapeMetadata

CACHE_NAME = ".capture-library-index.json"
CACHE_SCHEMA = "capture.library-index"
CACHE_VERSION = 1

STATE_KEYS = ("recording_state", "integrity_state", "signal_quality_state", "physical_sync_state", "archive_state")
STATE_DEFAULTS = {
    "recording_state": "complete",
    "integrity_state": "pending",
    "signal_quality_state": "unknown",
    "physical_sync_state": "unverified",
    "archive_state": "local_only",
}
SORT_KEYS = ("name", "date", "duration", "size", "digitised")

_SEARCH_FIELDS = ("label", "title", "location", "description", "operator_notes", "approximate_date", "recording_date")


@dataclass
class SessionRecord:
    """What the library knows about one session folder."""

    path: str
    folder: str
    layout_version: int = 2
    tape: dict[str, Any] = field(default_factory=dict)  # TapeMetadata fields, without bookkeeping
    title: str = ""
    label: str = ""
    duration_seconds: float | None = None
    master_size: int | None = None
    master_mtime: float | None = None
    total_size: int = 0
    derivatives: list[dict[str, Any]] = field(default_factory=list)  # {"name", "path", "size"}
    edits: list[str] = field(default_factory=list)
    thumbnail: str | None = None
    recording_state: str = STATE_DEFAULTS["recording_state"]
    integrity_state: str = STATE_DEFAULTS["integrity_state"]
    signal_quality_state: str = STATE_DEFAULTS["signal_quality_state"]
    physical_sync_state: str = STATE_DEFAULTS["physical_sync_state"]
    archive_state: str = STATE_DEFAULTS["archive_state"]
    conversion_count: int = 0
    missing: bool = False
    problems: list[str] = field(default_factory=list)

    @property
    def tape_id(self) -> str:
        return str(self.tape.get("tape_id", ""))

    @property
    def tags(self) -> list[str]:
        return list(self.tape.get("tags", []))

    @property
    def display_name(self) -> str:
        return self.title or self.label or self.folder

    def master_mtime_iso(self) -> str | None:
        if self.master_mtime is None:
            return None
        return datetime.fromtimestamp(self.master_mtime).astimezone().replace(tzinfo=None).isoformat(timespec="seconds")

    def states(self) -> dict[str, str]:
        return {key: getattr(self, key) for key in STATE_KEYS}

    def matches(self, text: str) -> bool:
        """Case-insensitive search; every word must appear somewhere in the record."""
        haystack = " \n ".join(
            [self.folder, self.title, self.label]
            + [str(self.tape.get(name, "")) for name in _SEARCH_FIELDS]
            + [str(item) for name in ("people", "tags") for item in self.tape.get(name, [])]
        ).casefold()
        return all(word in haystack for word in text.casefold().split())

    @classmethod
    def from_cache(cls, document: Any) -> SessionRecord | None:
        if not isinstance(document, dict) or not isinstance(document.get("path"), str):
            return None
        known = {f.name for f in fields(cls)}
        try:
            return cls(**{key: value for key, value in document.items() if key in known})
        except TypeError:
            return None


# ------------------------------------------------------------------ scanning
def _stat(path: Path) -> list[int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return [info.st_mtime_ns, info.st_size]


def fingerprint(root: Path | str) -> dict[str, Any]:
    """Cheap change detector for a session: stats of the files a record is built from."""
    paths = SessionPaths(root)
    watched = {
        ".": paths.root,
        "master": paths.master,
        "tape": paths.tape,
        "session": paths.session,
        "report": paths.report,
        "manifest": paths.manifest,
        "edits": paths.edits_dir,
        "derivatives": paths.derivatives_dir,
        "previews": paths.previews_dir,
        "reports": paths.reports_dir,
        "evidence": paths.evidence_dir,
    }
    for name in ("master-metadata.json", "conversion-history.json", "thumbnail.jpg"):
        found = paths.find(name)
        if found is not None:
            watched[name] = found
    return {key: value for key, value in ((key, _stat(path)) for key, path in watched.items()) if value is not None}


def _folder_size(root: Path) -> int:
    total = 0
    for directory, _, files in os.walk(root, onerror=lambda error: None):
        for name in files:
            try:
                total += os.lstat(os.path.join(directory, name)).st_size
            except OSError:
                pass
    return total


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 and math.isfinite(number) else None


def probe_duration(master: Path, timeout: float = 20) -> float | None:
    """Ask ffprobe for the master's duration; None when ffprobe is missing or the file is unreadable."""
    if shutil.which("ffprobe") is None or not master.is_file():
        return None
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(master)],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return _number(result.stdout.strip()) if result.returncode == 0 else None


def _duration(paths: SessionPaths, report: Any, probe: bool) -> float | None:
    found = paths.find("master-metadata.json")
    if found is not None:
        metadata, _ = read_json_checked(found)
        if isinstance(metadata, dict) and isinstance(metadata.get("format"), dict):
            duration = _number(metadata["format"].get("duration"))
            if duration:
                return duration
    if isinstance(report, dict):
        master = report.get("master")
        if isinstance(master, dict):
            for candidate in (master.get("duration"), master.get("duration_seconds")):
                if _number(candidate):
                    return _number(candidate)
            video = master.get("video")
            if isinstance(video, dict) and _number(video.get("end_pts")):
                return _number(video.get("end_pts"))
    if probe:
        duration = probe_duration(paths.master)
        if duration:
            return duration
    if isinstance(report, dict):
        return _number(report.get("capture_seconds"))
    return None


def derive_states(session: Any, tape: Any, report: Any) -> dict[str, str]:
    """The five independent states, from session.json when present, else from legacy files.

    Each state is decided on its own: an intentional early stop that passed its
    checks is ``stopped_early`` *and* ``passed``.
    """
    states = dict(STATE_DEFAULTS)
    explicit: dict[str, str] = {}
    if isinstance(session, dict):
        # The foundation's session metadata keeps the five states under "state".
        nested = next((session[key] for key in ("state", "states") if isinstance(session.get(key), dict)), {})
        for key in STATE_KEYS:
            value = session.get(key, nested.get(key, nested.get(key.removesuffix("_state"))))
            if isinstance(value, str) and value.strip():
                explicit[key] = value.strip().lower()

    checks = None
    if isinstance(tape, dict) and isinstance(tape.get("checks"), str):
        checks = tape["checks"]
    report_checks = report.get("automatic_checks") if isinstance(report, dict) else None
    errors = bool(report.get("errors")) if isinstance(report, dict) else False
    if isinstance(report_checks, str):
        # The first app wrote tape.json "checks": "pass" for a clean early stop; the report keeps the detail.
        if report_checks == "incomplete" and not errors:
            states["recording_state"], states["integrity_state"] = "stopped_early", "passed"
        elif report_checks == "incomplete":
            states["recording_state"], states["integrity_state"] = "interrupted", "failed"
        elif report_checks == "pass":
            states["integrity_state"] = "passed"
        elif report_checks == "fail":
            states["integrity_state"] = "failed"
    elif checks == "pass":
        states["integrity_state"] = "passed"
    elif checks == "incomplete":
        states["recording_state"], states["integrity_state"] = "stopped_early", "passed"
    elif checks == "fail":
        states["integrity_state"] = "failed"
    states.update(explicit)
    return states


def _conversion_count(paths: SessionPaths) -> int:
    count = 0
    found = paths.find("conversion-history.json")
    if found is not None:
        history, _ = read_json_checked(found)
        if isinstance(history, dict):
            history = next((history[key] for key in ("entries", "history", "conversions") if key in history), [])
        if isinstance(history, list):
            count = len(history)
    if count:
        return count
    sidecars = set()
    for folder in (paths.root, paths.derivatives_dir):
        if folder.is_dir():
            sidecars.update(path.name for path in folder.glob("*.convert.json"))
    return len(sidecars)


def _states(root: Path, session: Any, tape: Any, report: Any) -> dict[str, str]:
    """The five states exactly as the rest of the app reads them (``capture.metadata.session``),
    so the library's filters never disagree with what a recording's row says."""
    try:
        from capture.metadata.session import load_session

        state = load_session(root).state
        return {
            f"{name}_state": str(getattr(state, name).value) for name in (key[: -len("_state")] for key in STATE_KEYS)
        }
    except Exception:  # the library must list a recording whatever its metadata looks like
        return derive_states(session, tape, report)


def build_record(root: Path | str, probe: bool = True) -> SessionRecord:
    """Read one session folder into a record.  Never raises for bad metadata."""
    paths = SessionPaths(root)
    record = SessionRecord(path=str(paths.root), folder=paths.root.name, layout_version=paths.layout_version())

    tape_document, tape_problem = read_json_checked(paths.tape)
    if tape_problem == "missing":
        record.problems.append("tape.json is missing")
    elif tape_problem is not None:
        record.problems.append(f"tape.json is {tape_problem}")
    meta = TapeMetadata.from_dict(tape_document) if tape_problem is None else TapeMetadata(tape_id="")
    if tape_problem is None and meta.problem:
        record.problems.append(meta.problem)
    if tape_problem is None and isinstance(tape_document, dict) and not tape_document.get("tape_id"):
        meta.tape_id = ""  # an ID exists only once it has been saved
    summary = asdict(meta)
    for bookkeeping in ("schema_version", "problem", "extra"):
        summary.pop(bookkeeping, None)
    record.tape = summary
    record.label = meta.label or paths.root.name
    record.title = meta.title

    session, session_problem = read_json_checked(paths.session)
    if session_problem not in (None, "missing"):
        record.problems.append(f"session.json is {session_problem}")
    report, report_problem = read_json_checked(paths.report)
    if report_problem not in (None, "missing"):
        record.problems.append(f"report.json is {report_problem}")

    for key, value in _states(paths.root, session, tape_document, report).items():
        setattr(record, key, value)

    master = _stat(paths.master)
    if master is None:
        record.problems.append("master.mkv is missing")
    else:
        record.master_size = master[1]
        record.master_mtime = master[0] / 1e9
    record.duration_seconds = _duration(paths, report, probe and master is not None)
    record.total_size = _folder_size(paths.root)
    record.derivatives = [
        {"name": path.name, "path": str(path), "size": (_stat(path) or [0, 0])[1]} for path in paths.derivatives()
    ]
    record.edits = [path.stem for path in paths.edits()]
    thumbnail = paths.find("thumbnail.jpg")
    record.thumbnail = str(thumbnail) if thumbnail else None
    record.conversion_count = _conversion_count(paths)
    return record


def discover(root: Path | str) -> list[Path]:
    """Session folders directly inside ``root``; dot-folders such as the trash are skipped."""
    root = Path(root)
    try:
        children = sorted(child for child in root.iterdir() if not child.name.startswith("."))
    except OSError:
        return []
    return [child for child in children if child.is_dir() and SessionPaths(child).is_session()]


# --------------------------------------------------------------------- index
class LibraryIndex:
    """Searchable view of every session under one library folder."""

    def __init__(self, root: Path | str, probe: bool = True):
        self.root = Path(root)
        self.probe = probe
        self.cache_problem: str | None = None
        self._records: dict[str, SessionRecord] = {}
        self._fingerprints: dict[str, dict[str, Any]] = {}
        self._load_cache()

    @property
    def cache_path(self) -> Path:
        return self.root / CACHE_NAME

    def _load_cache(self) -> None:
        document, problem = read_json_checked(self.cache_path)
        if problem == "missing":
            return
        if problem is not None or not isinstance(document, dict) or document.get("schema_version") != CACHE_VERSION:
            self.cache_problem = problem or "index cache has an unexpected format"
            return
        sessions = document.get("sessions")
        if not isinstance(sessions, dict):
            self.cache_problem = "index cache has an unexpected format"
            return
        for folder, entry in sessions.items():
            if not isinstance(entry, dict):
                continue
            record = SessionRecord.from_cache(entry.get("record"))
            if record is None or not isinstance(entry.get("fingerprint"), dict):
                continue
            # The library may have been moved as a whole: trust the folder name, not the stored path.
            record.path, record.folder = str(self.root / folder), folder
            self._records[folder] = record
            self._fingerprints[folder] = entry["fingerprint"]

    def _save_cache(self) -> None:
        document = {
            "schema": CACHE_SCHEMA,
            "schema_version": CACHE_VERSION,
            "note": "Cache only. Safe to delete; it is rebuilt from the session folders.",
            "sessions": {
                folder: {"fingerprint": self._fingerprints.get(folder, {}), "record": asdict(record)}
                for folder, record in sorted(self._records.items())
            },
        }
        try:
            atomic_write_json(self.cache_path, document)
        except OSError as error:  # read-only or disconnected storage: the in-memory index still works
            self.cache_problem = f"index cache could not be saved: {error}"

    def _scan(self, use_cache: bool) -> list[SessionRecord]:
        previous_records, previous_prints = self._records, self._fingerprints
        self._records, self._fingerprints = {}, {}
        for folder in discover(self.root):
            current = fingerprint(folder)
            cached = previous_records.get(folder.name) if use_cache else None
            if cached is not None and not cached.missing and previous_prints.get(folder.name) == current:
                record = cached
            else:
                try:
                    record = build_record(folder, probe=self.probe)
                except OSError as error:
                    record = SessionRecord(path=str(folder), folder=folder.name, problems=[f"unreadable: {error}"])
            self._records[folder.name] = record
            self._fingerprints[folder.name] = current
        if use_cache:
            for name, record in previous_records.items():
                if name not in self._records:
                    record.missing = True
                    self._records[name] = record
                    self._fingerprints[name] = previous_prints.get(name, {})
        self._save_cache()
        return self.records()

    def rescan(self) -> list[SessionRecord]:
        """Pick up new, changed and vanished sessions, reusing unchanged cached records."""
        return self._scan(use_cache=True)

    def rebuild(self) -> list[SessionRecord]:
        """Throw the cache away and read every session folder again."""
        self.cache_problem = None
        return self._scan(use_cache=False)

    def forget(self, folder: str) -> None:
        """Drop a missing session from the index (the folder itself is not touched)."""
        if folder in self._records and self._records[folder].missing:
            del self._records[folder]
            self._fingerprints.pop(folder, None)
            self._save_cache()

    # ------------------------------------------------------------- queries
    def records(self, include_missing: bool = False) -> list[SessionRecord]:
        return [record for _, record in sorted(self._records.items()) if include_missing or not record.missing]

    def get(self, folder: str) -> SessionRecord | None:
        return self._records.get(folder)

    def missing(self) -> list[SessionRecord]:
        return [record for _, record in sorted(self._records.items()) if record.missing]

    def search(self, text: str, records: Iterable[SessionRecord] | None = None) -> list[SessionRecord]:
        pool = self.records() if records is None else list(records)
        return [record for record in pool if record.matches(text)] if text.strip() else pool

    def filter(
        self,
        records: Iterable[SessionRecord] | None = None,
        *,
        recording_state: str | Iterable[str] | None = None,
        integrity_state: str | Iterable[str] | None = None,
        signal_quality_state: str | Iterable[str] | None = None,
        physical_sync_state: str | Iterable[str] | None = None,
        archive_state: str | Iterable[str] | None = None,
        tag: str | Iterable[str] | None = None,
        has_derivatives: bool | None = None,
        has_problems: bool | None = None,
        missing: bool | None = False,
    ) -> list[SessionRecord]:
        """Records matching every given condition.  ``missing=None`` includes missing sessions too."""
        pool = self.records(include_missing=True) if records is None else list(records)
        wanted_states = {
            "recording_state": recording_state,
            "integrity_state": integrity_state,
            "signal_quality_state": signal_quality_state,
            "physical_sync_state": physical_sync_state,
            "archive_state": archive_state,
        }

        def as_set(value: str | Iterable[str]) -> set[str]:
            return {value.casefold()} if isinstance(value, str) else {item.casefold() for item in value}

        result = []
        for record in pool:
            if missing is not None and record.missing != missing:
                continue
            if any(
                wanted is not None and getattr(record, key).casefold() not in as_set(wanted)
                for key, wanted in wanted_states.items()
            ):
                continue
            if tag is not None and not as_set(tag) <= {item.casefold() for item in record.tags}:
                continue
            if has_derivatives is not None and bool(record.derivatives) != has_derivatives:
                continue
            if has_problems is not None and bool(record.problems) != has_problems:
                continue
            result.append(record)
        return result

    def sort(
        self, key: str = "name", reverse: bool = False, records: Iterable[SessionRecord] | None = None
    ) -> list[SessionRecord]:
        """Sort by name, date (recording date), duration, size or digitised.  Unknown values go last."""
        if key not in SORT_KEYS:
            raise ValueError(f"Cannot sort by '{key}'. Choose one of: {', '.join(SORT_KEYS)}.")
        pool = self.records() if records is None else list(records)

        def value(record: SessionRecord) -> Any:
            if key == "name":
                return _natural(record.display_name)
            if key == "date":
                return record.tape.get("recording_date") or None
            if key == "duration":
                return record.duration_seconds
            if key == "size":
                return record.total_size or None
            return record.tape.get("digitisation_date") or record.master_mtime_iso() or None

        known = sorted((r for r in pool if value(r) is not None), key=lambda r: (value(r), r.folder), reverse=reverse)
        return known + sorted((r for r in pool if value(r) is None), key=lambda r: r.folder)

    def tags(self) -> dict[str, int]:
        """Every tag in the library with how many sessions carry it."""
        counts: dict[str, int] = {}
        for record in self.records():
            for tag in record.tags:
                counts[tag] = counts.get(tag, 0) + 1
        return dict(sorted(counts.items(), key=lambda item: item[0].casefold()))

    def relocate(self, record: SessionRecord, search_roots: Iterable[Path | str]) -> Path | None:
        """Look for a missing session elsewhere, by tape ID first, then by folder name and master size."""
        fallback: Path | None = None
        for search_root in search_roots:
            for folder in discover(search_root):
                if folder == Path(record.path):
                    continue
                candidate = build_record(folder, probe=False)
                if record.tape_id and candidate.tape_id == record.tape_id:
                    return folder
                same_master = record.master_size is not None and candidate.master_size == record.master_size
                if fallback is None and not record.tape_id and folder.name == record.folder and same_master:
                    fallback = folder
        return fallback


def _natural(text: str) -> list[Any]:
    """Sort key that puts Tape-2 before Tape-10."""
    return [(0, int(part)) if part.isdigit() else (1, part.casefold()) for part in re.split(r"(\d+)", text) if part]
