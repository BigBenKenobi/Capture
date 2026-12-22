"""Tape metadata: who, what, when and which physical tape a session came from.

The metadata lives in ``tape.json`` beside the master and is never embedded in
or written to the master itself.  The file carries ``"schema_version": 1``; a
file without that key is the legacy version 0 written by the first app
(``{"tape": name, "started": iso, "finished": iso, "checks": "pass"}``) and
still loads.  Saving keeps every key this module does not know about, so the
legacy readers of ``tape``, ``checks``, ``started`` and ``finished`` keep working.
"""

from __future__ import annotations

import json
import shutil
import uuid
from dataclasses import dataclass, field, fields
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from capture.library._io import atomic_write_json, read_json_checked
from capture.library.layout import SessionPaths

SCHEMA = "capture.tape"
SCHEMA_VERSION = 1

RECORDING_MODES = ("", "SP", "LP", "EP", "SLP")

_TEXT_FIELDS = (
    "label",
    "title",
    "recording_date",
    "approximate_date",
    "location",
    "description",
    "tape_format",
    "tape_condition",
    "recording_mode",
    "playback_deck",
    "capture_device",
    "operator_notes",
    "digitisation_date",
)
_LIST_FIELDS = ("people", "tags", "related_parts")


def new_tape_id() -> str:
    return uuid.uuid4().hex


@dataclass
class TapeMetadata:
    """Everything recorded about one tape (or one part of a tape)."""

    tape_id: str = field(default_factory=new_tape_id)
    label: str = ""
    title: str = ""
    recording_date: str = ""  # ISO 8601: YYYY, YYYY-MM or YYYY-MM-DD
    approximate_date: str = ""  # free text, e.g. "summer 1994"
    people: list[str] = field(default_factory=list)
    location: str = ""
    description: str = ""
    tape_format: str = ""  # VHS, S-VHS, VHS-C, Video8 ...
    tape_condition: str = ""
    recording_mode: str = ""  # SP, LP, EP
    playback_deck: str = ""
    capture_device: str = ""
    operator_notes: str = ""
    tags: list[str] = field(default_factory=list)
    digitisation_date: str = ""
    part: int | None = None  # 1-based part number when a tape was captured in several parts
    related_parts: list[str] = field(default_factory=list)  # session folder names of the other parts
    custom: dict[str, Any] = field(default_factory=dict)

    # Not stored as fields of their own: bookkeeping from the last load.
    schema_version: int = field(default=SCHEMA_VERSION, compare=False)
    problem: str | None = field(default=None, compare=False)
    extra: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)

    @property
    def display_name(self) -> str:
        return self.title or self.label

    def to_dict(self) -> dict[str, Any]:
        """The JSON document: unknown and legacy keys first, then the schema fields."""
        document: dict[str, Any] = dict(self.extra)
        document["schema"] = SCHEMA
        document["schema_version"] = SCHEMA_VERSION
        document["tape_id"] = self.tape_id
        for name in _TEXT_FIELDS:
            document[name] = getattr(self, name)
        for name in _LIST_FIELDS:
            document[name] = list(getattr(self, name))
        document["part"] = self.part
        document["custom"] = dict(self.custom)
        document["tape"] = self.label  # legacy key, kept in step with the label
        return document

    @classmethod
    def from_dict(cls, document: Any) -> TapeMetadata:
        """Build from a parsed tape.json of any version; never raises on odd content."""
        if not isinstance(document, dict):
            return cls(problem="tape.json does not hold a JSON object", schema_version=0)
        known = {f.name for f in fields(cls)} - {"problem", "extra"}
        meta = cls()
        version = document.get("schema_version", 0)
        meta.schema_version = version if isinstance(version, int) else 0
        notes: list[str] = []
        if meta.schema_version > SCHEMA_VERSION:
            notes.append(f"tape.json is schema version {meta.schema_version}, newer than this app understands")
        tape_id = document.get("tape_id")
        if isinstance(tape_id, str) and tape_id.strip():
            meta.tape_id = tape_id.strip()
        for name in _TEXT_FIELDS:
            value = document.get(name)
            if value is None:
                continue
            setattr(meta, name, value if isinstance(value, str) else str(value))
        for name in _LIST_FIELDS:
            value = document.get(name)
            if isinstance(value, str):
                value = [value]
            if isinstance(value, list):
                setattr(meta, name, [str(item) for item in value if str(item).strip()])
        part = document.get("part")
        if isinstance(part, int) and not isinstance(part, bool) and part > 0:
            meta.part = part
        if isinstance(document.get("custom"), dict):
            meta.custom = dict(document["custom"])
        # Legacy version 0 keys.
        if not meta.label and isinstance(document.get("tape"), str):
            meta.label = document["tape"]
        if not meta.digitisation_date and isinstance(document.get("started"), str):
            meta.digitisation_date = document["started"]
        meta.extra = {key: value for key, value in document.items() if key not in known and key != "schema"}
        meta.problem = "; ".join(notes) or None
        return meta


def _parse_iso_date(text: str, allow_time: bool) -> bool:
    text = text.strip()
    for pattern, length in (("%Y", 4), ("%Y-%m", 7), ("%Y-%m-%d", 10)):
        if len(text) == length:
            try:
                datetime.strptime(text, pattern)  # noqa: DTZ007 - a calendar date has no time zone
                return True
            except ValueError:
                return False
    if not allow_time:
        return False
    try:
        datetime.fromisoformat(text)
        return True
    except ValueError:
        return False


def validate(meta: TapeMetadata) -> list[str]:
    """Human-readable problems with the metadata; an empty list means it is fine."""
    problems: list[str] = []
    if not meta.tape_id.strip():
        problems.append("The tape has no unique ID.")
    if meta.recording_date and not _parse_iso_date(meta.recording_date, allow_time=False):
        problems.append(
            f"Recording date '{meta.recording_date}' is not a date like 1994, 1994-07 or 1994-07-23. "
            "Use the approximate date field for anything less exact."
        )
    elif (
        len(meta.recording_date.strip()) == 10
        and date.fromisoformat(meta.recording_date.strip()) > datetime.now().astimezone().date()
    ):
        problems.append(f"Recording date {meta.recording_date} is in the future.")
    if meta.digitisation_date and not _parse_iso_date(meta.digitisation_date, allow_time=True):
        problems.append(f"Digitisation date '{meta.digitisation_date}' is not a valid date or date and time.")
    if meta.recording_mode and meta.recording_mode.upper() not in RECORDING_MODES:
        problems.append(f"Recording mode '{meta.recording_mode}' is not one of SP, LP or EP.")
    if meta.part is not None and meta.part < 1:
        problems.append("Part number must be 1 or more.")
    for name in ("people", "tags"):
        values = [value.strip().casefold() for value in getattr(meta, name)]
        if len(values) != len(set(values)):
            problems.append(f"The {name} list has a repeated entry.")
    try:
        json.dumps(meta.custom)
    except (TypeError, ValueError):
        problems.append("Custom metadata holds a value that cannot be saved.")
    return problems


def load_tape(session_root: Path | str) -> TapeMetadata:
    """Load tape.json; a missing or damaged file gives defaults with ``problem`` set.

    The returned object for a missing or damaged file has a fresh ``tape_id``
    that only becomes permanent when the metadata is saved.
    """
    paths = SessionPaths(session_root)
    document, problem = read_json_checked(paths.tape)
    if problem is not None:
        meta = TapeMetadata(label=paths.root.name, schema_version=0)
        meta.problem = "tape.json is missing" if problem == "missing" else f"tape.json is {problem}"
        return meta
    meta = TapeMetadata.from_dict(document)
    if not isinstance(document, dict) and not meta.label:
        meta.label = paths.root.name
    return meta


def save_tape(session_root: Path | str, meta: TapeMetadata) -> Path:
    """Write tape.json atomically, keeping keys other code put in the file.

    Keys currently on disk that this module does not own (for example the
    ``checks`` and ``finished`` values the recorder writes) are kept even if
    they appeared after ``meta`` was loaded.  A damaged file is copied aside
    as ``tape.json.damaged-<timestamp>`` before it is replaced.
    """
    paths = SessionPaths(session_root)
    on_disk, problem = read_json_checked(paths.tape)
    if problem not in (None, "missing") or (problem is None and not isinstance(on_disk, dict)):
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        aside = paths.tape.with_name(f"{paths.tape.name}.damaged-{stamp}")
        counter = 1
        while aside.exists():
            counter += 1
            aside = paths.tape.with_name(f"{paths.tape.name}.damaged-{stamp}-{counter}")
        try:
            shutil.copy2(paths.tape, aside)
        except OSError as error:
            raise OSError(f"Could not keep a copy of the damaged tape.json, so it was not replaced: {error}") from error
        on_disk = None
    document = meta.to_dict()
    if isinstance(on_disk, dict):
        owned = set(TapeMetadata().to_dict())
        merged = {key: value for key, value in on_disk.items() if key not in owned}
        merged.update(document)
        document = merged
    atomic_write_json(paths.tape, document)
    meta.schema_version = SCHEMA_VERSION
    meta.problem = None
    meta.extra = {key: value for key, value in document.items() if key not in set(TapeMetadata().to_dict())}
    return paths.tape


def export_tags(meta: TapeMetadata) -> dict[str, str]:
    """Container tags to embed in exported files; only fields that have a value.

    Keys are the generic FFmpeg metadata names, which Matroska and MP4 both
    store.  The master is never tagged with these.
    """
    tags: dict[str, str] = {}

    def put(key: str, value: str) -> None:
        if value and value.strip():
            tags[key] = value.strip()

    put("title", meta.title or meta.label)
    put("date", meta.recording_date or meta.approximate_date)
    put("description", meta.description)
    put("comment", meta.operator_notes)
    put("location", meta.location)
    put("artist", ", ".join(person for person in meta.people if person.strip()))
    put("keywords", ", ".join(tag for tag in meta.tags if tag.strip()))
    put("album", meta.label if meta.title and meta.label != meta.title else "")
    if meta.part:
        put("track", str(meta.part))
    put("source_tape_id", meta.tape_id)
    put("source_tape_format", meta.tape_format)
    put("digitisation_date", meta.digitisation_date)
    return tags
