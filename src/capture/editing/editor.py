"""The editing session: every change is undoable and nothing touches the master.

``Editor`` holds an immutable ``EditDocument`` plus undo and redo stacks.  The
app's editing screen calls these methods; ``save()`` writes the edit lists to
the session's ``edits/`` folder and ``Editor.open()`` reads them back, so
edits can be reopened and changed later.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from capture.editing.edl import (
    EditDocument,
    EditError,
    Marker,
    Programme,
    check_name,
    load_edits,
    normalise_ranges,
    save_edits,
    validate,
)

UNDO_LIMIT = 500


class Editor:
    def __init__(self, document: EditDocument | None = None, session_root: Path | str | None = None):
        self.document = document or EditDocument()
        self.session_root = Path(session_root) if session_root is not None else None
        self.load_problems: list[str] = []
        self._undo: list[tuple[str, EditDocument]] = []
        self._redo: list[tuple[str, EditDocument]] = []
        self._saved = self.document

    # ------------------------------------------------------------- lifecycle
    @classmethod
    def open(cls, session_root: Path | str, frame_rate: str = "", master_frames: int | None = None) -> Editor:
        """Open a session's saved edits.  Pass the master's frame rate and length when known."""
        loaded = load_edits(session_root)
        document = loaded.document
        if frame_rate or master_frames is not None:
            document = replace(
                document,
                frame_rate=frame_rate or document.frame_rate,
                master_frames=master_frames if master_frames is not None else document.master_frames,
            )
        editor = cls(document, session_root)
        editor.load_problems = loaded.problems
        return editor

    def save(self) -> list[Path]:
        if self.session_root is None:
            raise EditError("This edit has no recording folder to save into.")
        problems = [p for p in validate(self.document) if "nothing is selected" not in p]
        if problems:
            raise EditError("These edits cannot be saved yet: " + " ".join(problems))
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        written = save_edits(self.session_root, self.document, stamp)
        self._saved = self.document
        return written

    @property
    def dirty(self) -> bool:
        return self.document != self._saved

    # ------------------------------------------------------------- undo/redo
    def _apply(self, description: str, document: EditDocument) -> None:
        if document == self.document:
            return
        self._undo.append((description, self.document))
        del self._undo[:-UNDO_LIMIT]
        self._redo.clear()
        self.document = document

    def can_undo(self) -> bool:
        return bool(self._undo)

    def can_redo(self) -> bool:
        return bool(self._redo)

    def undo_description(self) -> str | None:
        return self._undo[-1][0] if self._undo else None

    def redo_description(self) -> str | None:
        return self._redo[-1][0] if self._redo else None

    def undo(self) -> str | None:
        if not self._undo:
            return None
        description, previous = self._undo.pop()
        self._redo.append((description, self.document))
        self.document = previous
        return description

    def redo(self) -> str | None:
        if not self._redo:
            return None
        description, following = self._redo.pop()
        self._undo.append((description, self.document))
        self.document = following
        return description

    # ------------------------------------------------------------ programmes
    def _ranges(self, ranges) -> tuple[tuple[int, int], ...]:
        return normalise_ranges(ranges, self.document.master_frames)

    def _check_frame(self, frame: int) -> int:
        frame = int(frame)
        total = self.document.master_frames
        if frame < 0 or (total is not None and frame >= total):
            raise EditError(f"Frame {frame} is outside the recording.")
        return frame

    def next_name(self, prefix: str = "programme-") -> str:
        number = 1
        while f"{prefix}{number:02d}" in self.document.names():
            number += 1
        return f"{prefix}{number:02d}"

    def add_programme(self, in_frame: int, out_frame: int, name: str | None = None, title: str = "") -> Programme:
        """Mark a new programme from ``in_frame`` up to (not including) ``out_frame``."""
        name = name or self.next_name()
        check_name(name)
        if name in self.document.names():
            raise EditError(f"There is already a programme called {name!r}.")
        programme = Programme(name=name, title=title, ranges=self._ranges([(in_frame, out_frame)]))
        self._apply(f"Add {name}", self.document.with_programme(programme))
        return programme

    def remove_programme(self, name: str) -> None:
        self.document.programme(name)
        remaining = tuple(item for item in self.document.programmes if item.name != name)
        self._apply(f"Remove {name}", replace(self.document, programmes=remaining))

    def rename_programme(self, name: str, new_name: str) -> None:
        programme = self.document.programme(name)
        check_name(new_name)
        if new_name != name and new_name in self.document.names():
            raise EditError(f"There is already a programme called {new_name!r}.")
        self._apply(f"Rename {name}", self.document.with_programme(replace(programme, name=new_name), name))

    def set_title(self, name: str, title: str) -> None:
        programme = self.document.programme(name)
        self._apply(f"Title {name}", self.document.with_programme(replace(programme, title=title)))

    def set_metadata(self, name: str, key: str, value: str | None) -> None:
        """Set (or with None, clear) a tag embedded in this programme's exports."""
        programme = self.document.programme(name)
        tags = dict(programme.metadata)
        if value is None or value == "":
            tags.pop(key, None)
        else:
            tags[str(key)] = str(value)
        updated = replace(programme, metadata=tuple(sorted(tags.items())))
        self._apply(f"Edit details of {name}", self.document.with_programme(updated))

    def _set_ranges(self, description: str, programme: Programme, ranges) -> None:
        ranges = self._ranges(ranges)
        chapters = tuple(c for c in programme.chapters if any(start <= c.frame < end for start, end in ranges))
        self._apply(description, self.document.with_programme(replace(programme, ranges=ranges, chapters=chapters)))

    def set_in(self, name: str, frame: int) -> None:
        """Move the programme's in point (the first frame kept)."""
        programme = self.document.programme(name)
        if not programme.ranges:
            raise EditError("Set an out point too: this programme has nothing selected yet.")
        frame = int(frame)
        ranges = [(s, e) for s, e in programme.ranges if e > frame]
        if not ranges:
            raise EditError("The in point must be before the out point.")
        ranges[0] = (frame, ranges[0][1])
        self._set_ranges(f"Set in point of {name}", programme, ranges)

    def set_out(self, name: str, frame: int) -> None:
        """Move the programme's out point (the first frame *not* kept)."""
        programme = self.document.programme(name)
        if not programme.ranges:
            raise EditError("Set an in point first: this programme has nothing selected yet.")
        frame = int(frame)
        ranges = [(s, e) for s, e in programme.ranges if s < frame]
        if not ranges:
            raise EditError("The out point must be after the in point.")
        ranges[-1] = (ranges[-1][0], frame)
        self._set_ranges(f"Set out point of {name}", programme, ranges)

    def trim(self, name: str, lead_in: int = 0, tail: int = 0) -> None:
        """Drop ``lead_in`` frames from the start and ``tail`` frames from the end."""
        programme = self.document.programme(name)
        if lead_in < 0 or tail < 0 or lead_in + tail >= programme.frames:
            raise EditError("Trimming that much would leave nothing.")
        ranges = list(programme.ranges)
        while lead_in:
            start, end = ranges[0]
            cut = min(lead_in, end - start)
            ranges[0:1] = [] if cut == end - start else [(start + cut, end)]
            lead_in -= cut
        while tail:
            start, end = ranges[-1]
            cut = min(tail, end - start)
            ranges[-1:] = [] if cut == end - start else [(start, end - cut)]
            tail -= cut
        self._set_ranges(f"Trim {name}", programme, ranges)

    def cut_out(self, name: str, from_frame: int, to_frame: int) -> None:
        """Remove frames ``from_frame`` up to (not including) ``to_frame`` from inside a programme."""
        programme = self.document.programme(name)
        if to_frame <= from_frame:
            raise EditError("The end of the cut must be after its start.")
        ranges = []
        for start, end in programme.ranges:
            if start < from_frame:
                ranges.append((start, min(end, from_frame)))
            if end > to_frame:
                ranges.append((max(start, to_frame), end))
        if not ranges:
            raise EditError("That cut would remove the whole programme.")
        self._set_ranges(f"Cut a section out of {name}", programme, ranges)

    def split_programme(self, name: str, frame: int, new_name: str | None = None, new_title: str = "") -> Programme:
        """Split at ``frame``: the first programme ends just before it, the new one starts on it."""
        programme = self.document.programme(name)
        frame = int(frame)
        first = [(s, min(e, frame)) for s, e in programme.ranges if s < frame]
        second = [(max(s, frame), e) for s, e in programme.ranges if e > frame]
        if not first or not second:
            raise EditError("Split inside the programme, not at or beyond its ends.")
        new_name = new_name or self.next_name()
        check_name(new_name)
        if new_name in self.document.names():
            raise EditError(f"There is already a programme called {new_name!r}.")
        ranges_a, ranges_b = self._ranges(first), self._ranges(second)
        part_a = replace(programme, ranges=ranges_a, chapters=tuple(c for c in programme.chapters if c.frame < frame))
        part_b = Programme(
            name=new_name,
            title=new_title,
            ranges=ranges_b,
            chapters=tuple(c for c in programme.chapters if c.frame >= frame),
            metadata=programme.metadata,
        )
        position = self.document.names().index(name) + 1
        programmes = list(self.document.with_programme(part_a).programmes)
        programmes.insert(position, part_b)
        self._apply(f"Split {name}", replace(self.document, programmes=tuple(programmes)))
        return part_b

    def split_tape(self, cut_frames: list[int], names: list[str] | None = None, titles: list[str] | None = None):
        """Divide the whole tape at ``cut_frames`` into ``len(cut_frames) + 1`` named recordings."""
        total = self.document.master_frames
        if total is None:
            raise EditError("The length of the recording is not known yet.")
        cuts = sorted({int(frame) for frame in cut_frames})
        if any(frame <= 0 or frame >= total for frame in cuts):
            raise EditError("Every split point must be inside the recording.")
        bounds = [0, *cuts, total]
        count = len(bounds) - 1
        document = self.document
        created = []
        for position in range(count):
            if names and position < len(names):
                name = names[position]
            else:
                number = 1
                while f"programme-{number:02d}" in document.names():
                    number += 1
                name = f"programme-{number:02d}"
            check_name(name)
            if name in document.names():
                raise EditError(f"There is already a programme called {name!r}.")
            title = titles[position] if titles and position < len(titles) else ""
            programme = Programme(name=name, title=title, ranges=((bounds[position], bounds[position + 1]),))
            document = document.with_programme(programme)
            created.append(programme)
        self._apply(f"Split tape into {count} recordings", document)
        return created

    # ------------------------------------------------- bookmarks and chapters
    def add_bookmark(self, frame: int, title: str = "") -> Marker:
        marker = Marker(self._check_frame(frame), title)
        others = tuple(b for b in self.document.bookmarks if b.frame != marker.frame)
        self._apply("Add bookmark", replace(self.document, bookmarks=tuple(sorted((*others, marker)))))
        return marker

    def remove_bookmark(self, frame: int) -> None:
        remaining = tuple(b for b in self.document.bookmarks if b.frame != frame)
        self._apply("Remove bookmark", replace(self.document, bookmarks=remaining))

    def rename_bookmark(self, frame: int, title: str) -> None:
        if not any(b.frame == frame for b in self.document.bookmarks):
            raise EditError(f"There is no bookmark at frame {frame}.")
        bookmarks = tuple(Marker(b.frame, title) if b.frame == frame else b for b in self.document.bookmarks)
        self._apply("Rename bookmark", replace(self.document, bookmarks=bookmarks))

    def add_chapter(self, name: str, frame: int, title: str = "") -> Marker:
        programme = self.document.programme(name)
        if not programme.contains(int(frame)):
            raise EditError("A chapter must start inside the programme.")
        marker = Marker(int(frame), title)
        others = tuple(c for c in programme.chapters if c.frame != marker.frame)
        updated = replace(programme, chapters=tuple(sorted((*others, marker))))
        self._apply(f"Add chapter to {name}", self.document.with_programme(updated))
        return marker

    def remove_chapter(self, name: str, frame: int) -> None:
        programme = self.document.programme(name)
        updated = replace(programme, chapters=tuple(c for c in programme.chapters if c.frame != frame))
        self._apply(f"Remove chapter from {name}", self.document.with_programme(updated))

    def markers(self) -> list[int]:
        """Every frame worth jumping to: bookmarks, chapter starts, in and out points."""
        frames = {b.frame for b in self.document.bookmarks}
        for programme in self.document.programmes:
            frames.update(c.frame for c in programme.chapters)
            for start, end in programme.ranges:
                frames.update((start, end))
        return sorted(frames)

    def problems(self) -> list[str]:
        return validate(self.document)
