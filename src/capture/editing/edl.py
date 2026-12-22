"""Edit decision lists: what to cut from a master, stored beside it, never in it.

One file per programme lives in the session's ``edits/`` folder::

    edits/programme-01.json
    edits/programme-02.json
    edits/bookmarks.json        (tape-wide bookmarks)

A programme is a named list of frame ranges of the master.  Frames are counted
from 0; ``in`` is the first frame kept and ``out`` is the first frame *not*
kept, so ``out - in`` is the length and two programmes that share a boundary
never share a frame.  Nothing in this module opens the master for writing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from capture.library._io import atomic_write_json, read_json_checked
from capture.library.layout import SessionPaths

SCHEMA = "capture.edl"
BOOKMARK_SCHEMA = "capture.bookmarks"
SCHEMA_VERSION = 1
BOOKMARKS_NAME = "bookmarks"

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_KNOWN = {"schema", "schema_version", "name", "title", "master", "frame_rate", "master_frames", "ranges", "chapters",
          "metadata", "notes"}  # fmt: skip


class EditError(ValueError):
    """An edit that cannot be applied; the message is written for the person editing."""


@dataclass(frozen=True, order=True)
class Marker:
    """A named frame of the master: a bookmark, or a chapter start inside a programme."""

    frame: int
    title: str = ""


@dataclass(frozen=True)
class Programme:
    """One named recording cut from a tape."""

    name: str
    title: str = ""
    ranges: tuple[tuple[int, int], ...] = ()
    chapters: tuple[Marker, ...] = ()
    metadata: tuple[tuple[str, str], ...] = ()
    notes: str = ""
    extra: tuple[tuple[str, Any], ...] = field(default=(), compare=False)

    @property
    def frames(self) -> int:
        return sum(end - start for start, end in self.ranges)

    @property
    def first_frame(self) -> int | None:
        return self.ranges[0][0] if self.ranges else None

    @property
    def last_frame(self) -> int | None:
        """The last frame kept (inclusive)."""
        return self.ranges[-1][1] - 1 if self.ranges else None

    def contains(self, frame: int) -> bool:
        return any(start <= frame < end for start, end in self.ranges)

    def output_frame(self, frame: int) -> int | None:
        """Where a master frame lands in the exported programme, or None when it is cut."""
        offset = 0
        for start, end in self.ranges:
            if start <= frame < end:
                return offset + frame - start
            offset += end - start
        return None

    def to_dict(self, frame_rate: str = "", master_frames: int | None = None) -> dict[str, Any]:
        document: dict[str, Any] = dict(self.extra)
        document.update(
            {
                "schema": SCHEMA,
                "schema_version": SCHEMA_VERSION,
                "name": self.name,
                "title": self.title,
                "master": "master.mkv",
                "frame_rate": frame_rate,
                "master_frames": master_frames,
                "ranges": [{"in": start, "out": end} for start, end in self.ranges],
                "chapters": [{"frame": marker.frame, "title": marker.title} for marker in self.chapters],
                "metadata": dict(self.metadata),
                "notes": self.notes,
            }
        )
        return document


@dataclass(frozen=True)
class EditDocument:
    """Every edit decision for one tape.  Immutable: each edit makes a new document."""

    frame_rate: str = ""
    master_frames: int | None = None
    programmes: tuple[Programme, ...] = ()
    bookmarks: tuple[Marker, ...] = ()

    def programme(self, name: str) -> Programme:
        for programme in self.programmes:
            if programme.name == name:
                return programme
        raise EditError(f"There is no programme called {name!r}.")

    def names(self) -> list[str]:
        return [programme.name for programme in self.programmes]

    def with_programme(self, programme: Programme, old_name: str | None = None) -> EditDocument:
        """Replace the programme called ``old_name`` (default: same name), or append a new one."""
        target = old_name or programme.name
        if target in self.names():
            programmes = tuple(programme if item.name == target else item for item in self.programmes)
        else:
            programmes = (*self.programmes, programme)
        return replace(self, programmes=programmes)


# ------------------------------------------------------------------ validation
def valid_name(name: str) -> bool:
    return bool(_NAME.match(name)) and name != BOOKMARKS_NAME


def check_name(name: str) -> None:
    if not valid_name(name):
        raise EditError(
            f"{name!r} cannot be used as a programme name. Use letters, digits, dots, dashes and underscores "
            f"(it becomes a file name), and not {BOOKMARKS_NAME!r}."
        )


def normalise_ranges(ranges, master_frames: int | None = None) -> tuple[tuple[int, int], ...]:
    """Validate, sort and join touching ranges.  Overlaps are refused, not silently merged."""
    cleaned = []
    for item in ranges:
        try:
            start, end = (int(item["in"]), int(item["out"])) if isinstance(item, dict) else (int(item[0]), int(item[1]))
        except (KeyError, TypeError, ValueError, IndexError) as error:
            raise EditError(f"A range needs whole-number in and out frames ({item!r}).") from error
        if start < 0:
            raise EditError("An in point cannot be before the first frame.")
        if end <= start:
            raise EditError(f"The out point ({end}) must be after the in point ({start}).")
        if master_frames is not None and end > master_frames:
            raise EditError(f"The out point ({end}) is past the end of the recording ({master_frames} frames).")
        cleaned.append((start, end))
    cleaned.sort()
    joined: list[tuple[int, int]] = []
    for start, end in cleaned:
        if joined and start < joined[-1][1]:
            raise EditError("Two ranges of one programme overlap.")
        if joined and start == joined[-1][1]:
            joined[-1] = (joined[-1][0], end)
        else:
            joined.append((start, end))
    return tuple(joined)


def validate(document: EditDocument) -> list[str]:
    """Plain-language problems with a document; an empty list means it can be exported."""
    problems = []
    seen: set[str] = set()
    for programme in document.programmes:
        if not valid_name(programme.name):
            problems.append(f"{programme.name!r} is not a usable programme name.")
        if programme.name in seen:
            problems.append(f"Two programmes are called {programme.name!r}.")
        seen.add(programme.name)
        if not programme.ranges:
            problems.append(f"{programme.name}: nothing is selected.")
        try:
            if normalise_ranges(programme.ranges, document.master_frames) != programme.ranges:
                problems.append(f"{programme.name}: ranges are out of order.")
        except EditError as error:
            problems.append(f"{programme.name}: {error}")
        for chapter in programme.chapters:
            if not programme.contains(chapter.frame):
                problems.append(f"{programme.name}: chapter {chapter.title!r} is in a part that is cut out.")
    for bookmark in document.bookmarks:
        if bookmark.frame < 0 or (document.master_frames is not None and bookmark.frame >= document.master_frames):
            problems.append(f"Bookmark {bookmark.title!r} is outside the recording.")
    return problems


# ---------------------------------------------------------------------- files
def _markers(items) -> tuple[Marker, ...]:
    markers = []
    for item in items if isinstance(items, list) else []:
        try:
            markers.append(Marker(int(item["frame"]), str(item.get("title", ""))))
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    return tuple(sorted(set(markers)))


def programme_from_dict(document: dict[str, Any], fallback_name: str = "") -> Programme:
    name = str(document.get("name") or fallback_name)
    metadata = document.get("metadata")
    return Programme(
        name=name,
        title=str(document.get("title") or ""),
        ranges=normalise_ranges(document.get("ranges") or []),
        chapters=_markers(document.get("chapters")),
        metadata=tuple(sorted((str(k), str(v)) for k, v in metadata.items())) if isinstance(metadata, dict) else (),
        notes=str(document.get("notes") or ""),
        extra=tuple((key, value) for key, value in document.items() if key not in _KNOWN),
    )


@dataclass
class LoadResult:
    document: EditDocument
    problems: list[str] = field(default_factory=list)


def load_edits(session_root: Path | str) -> LoadResult:
    """Read every edit list of a session.  Damaged files are reported and left untouched."""
    paths = SessionPaths(session_root)
    programmes: list[Programme] = []
    bookmarks: tuple[Marker, ...] = ()
    problems: list[str] = []
    frame_rate = ""
    master_frames: int | None = None
    for path in paths.edits():
        value, problem = read_json_checked(path)
        if problem or not isinstance(value, dict):
            problems.append(f"{path.name}: {problem or 'not an edit list'}; left as it is.")
            continue
        if path.stem == BOOKMARKS_NAME or value.get("schema") == BOOKMARK_SCHEMA:
            bookmarks = _markers(value.get("bookmarks"))
            continue
        if int(value.get("schema_version") or 0) > SCHEMA_VERSION:
            problems.append(f"{path.name}: written by a newer version of Capture; left as it is.")
            continue
        try:
            programme = programme_from_dict(value, path.stem)
        except EditError as error:
            problems.append(f"{path.name}: {error}")
            continue
        if programme.name != path.stem:
            programme = replace(programme, name=path.stem)
        programmes.append(programme)
        frame_rate = frame_rate or str(value.get("frame_rate") or "")
        if isinstance(value.get("master_frames"), int):
            master_frames = value["master_frames"]
    programmes.sort(key=lambda item: (item.first_frame if item.first_frame is not None else 1 << 62, item.name))
    return LoadResult(EditDocument(frame_rate, master_frames, tuple(programmes), bookmarks), problems)


def save_edits(session_root: Path | str, document: EditDocument, stamp: str) -> list[Path]:
    """Write one file per programme.  Files of programmes that no longer exist are moved to
    ``edits/removed/`` (never deleted), and files this module could not read are left alone."""
    paths = SessionPaths(session_root)
    for programme in document.programmes:
        check_name(programme.name)
    if len(set(document.names())) != len(document.programmes):
        raise EditError("Two programmes have the same name.")
    written = []
    keep = {programme.name for programme in document.programmes} | {BOOKMARKS_NAME}
    for path in paths.edits():
        value, problem = read_json_checked(path)
        ours = not problem and isinstance(value, dict) and value.get("schema") == SCHEMA
        newer = ours and int(value.get("schema_version") or 0) > SCHEMA_VERSION
        if path.stem not in keep and ours and not newer:
            removed = paths.edits_dir / "removed"
            removed.mkdir(parents=True, exist_ok=True)
            path.rename(removed / f"{path.stem}-{stamp}.json")
    for programme in document.programmes:
        target = paths.edit(programme.name)
        atomic_write_json(target, programme.to_dict(document.frame_rate, document.master_frames))
        written.append(target)
    bookmark_path = paths.edit(BOOKMARKS_NAME)
    if document.bookmarks or bookmark_path.exists():
        atomic_write_json(
            bookmark_path,
            {
                "schema": BOOKMARK_SCHEMA,
                "schema_version": SCHEMA_VERSION,
                "frame_rate": document.frame_rate,
                "bookmarks": [{"frame": marker.frame, "title": marker.title} for marker in document.bookmarks],
            },
        )
        written.append(bookmark_path)
    return written
