"""Batch tape workflow: digitise a shelf of tapes with little repeated typing.

A ``BatchSession`` lives in ``<library root>/.capture-batch.json``.  It holds a
queue of tape names, automatic numbering, reusable metadata templates and the
capture settings to reuse.  Recording, verification, conversion and backup are
tracked independently for each tape, so the next tape can be recorded while
the previous one is still waiting to be verified.

This module only plans and records progress.  It never creates session
folders, and it never opens, moves or changes a master file; the capture,
verification, conversion and backup engines do the real work and report back.
"""

from __future__ import annotations

import os
import re
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from capture.library._io import atomic_write_json, read_json_checked
from capture.library.layout import SessionPaths

SCHEMA = "capture.batch"
SCHEMA_VERSION = 1
BATCH_FILE = ".capture-batch.json"

# Recording progress of one queue item.
QUEUED = "queued"
RECORDING = "recording"
RECORDED = "recorded"
INTERRUPTED = "interrupted"
RECORDING_STATES = (QUEUED, RECORDING, RECORDED, INTERRUPTED)

# Progress of each follow-up step, independent of the others.
NOT_STARTED = "not_started"  # nothing recorded yet, so nothing to do
PENDING = "pending"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
STEP_STATES = (NOT_STARTED, PENDING, RUNNING, DONE, FAILED)

STEPS = ("verification", "conversion", "backup")

_PART = re.compile(r"-part-(\d+)$", re.IGNORECASE)


def safe_folder_name(name: str) -> str:
    """Turn a tape name into one folder name: no separators, no leading dots."""
    cleaned = re.sub(r"[^\w.\- ]+", "-", name.strip(), flags=re.UNICODE)
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip(" .-")
    return cleaned or "Tape"


def used_numbers(names: Iterable[str], prefix: str = "Tape-") -> set[int]:
    """Numbers already taken by names such as ``Tape-007`` or ``Tape-007-part-02``."""
    pattern = re.compile(rf"^{re.escape(prefix)}(\d+)(?!\d)", re.IGNORECASE)
    taken = set()
    for name in names:
        match = pattern.match(name)
        if match:
            taken.add(int(match.group(1)))
    return taken


def next_tape_name(root: Path | str, prefix: str = "Tape-", width: int = 3, also: Iterable[str] = ()) -> str:
    """The next unused automatic name, looking at folders in ``root`` and the names in ``also``."""
    names = list(also)
    try:
        names += [entry.name for entry in Path(root).iterdir()]
    except OSError:
        pass
    taken = used_numbers(names, prefix)
    return f"{prefix}{(max(taken) + 1 if taken else 1):0{max(1, width)}d}"


@dataclass
class TapeItem:
    """One recording in the queue: a whole tape, or one part of a tape."""

    name: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    tape_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    part: int = 1
    state: str = QUEUED
    folder: str | None = None
    template: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    verification: str = NOT_STARTED
    conversion: str = NOT_STARTED
    backup: str = NOT_STARTED
    duration_seconds: float | None = None
    stopped_early: bool = False
    started: str | None = None
    finished: str | None = None
    notes: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> TapeItem:
        """Load one saved item, dropping fields of the wrong type; raises ValueError without a usable name."""
        if not isinstance(raw.get("name"), str) or not raw["name"].strip():
            raise ValueError("A saved tape has no name.")
        types: dict[str, tuple[type, ...]] = {
            "name": (str,), "id": (str,), "tape_id": (str,), "state": (str,), "verification": (str,),
            "conversion": (str,), "backup": (str,), "folder": (str, type(None)), "template": (str, type(None)),
            "started": (str, type(None)), "finished": (str, type(None)), "metadata": (dict,), "notes": (dict,),
            "duration_seconds": (int, float, type(None)),
        }  # fmt: skip
        known = {key: raw[key] for key, allowed in types.items() if key in raw and isinstance(raw[key], allowed)}
        item = cls(**known)
        part = raw.get("part")
        item.part = part if isinstance(part, int) and not isinstance(part, bool) and part >= 1 else 1
        item.stopped_early = raw.get("stopped_early") is True
        if item.state not in RECORDING_STATES:
            item.state = QUEUED
        for step in STEPS:
            if getattr(item, step) not in STEP_STATES:
                setattr(item, step, NOT_STARTED)
        return item


@dataclass(frozen=True)
class PreparedRecording:
    """Everything needed to start the next recording.  Nothing is on disk yet."""

    item_id: str
    name: str
    folder: Path
    tape: dict[str, Any]
    capture_settings: dict[str, Any]


class BatchSession:
    """The persistent batch queue for one library folder."""

    def __init__(self, root: Path | str, today: Callable[[], date] = date.today):
        self.root = Path(root)
        self.path = self.root / BATCH_FILE
        self._today = today
        self.items: list[TapeItem] = []
        self.templates: dict[str, dict[str, Any]] = {}
        self.capture_settings: dict[str, Any] = {}
        self.prefix = "Tape-"
        self.width = 3
        self.default_template: str | None = None
        self.load_problem: str | None = None
        self.damaged_copy: Path | None = None
        self.skipped_items = 0
        self._load()

    # ---------------------------------------------------------- persistence
    def _load(self) -> None:
        raw, problem = read_json_checked(self.path)
        if problem == "missing":
            return
        if problem is None and not isinstance(raw, dict):
            problem = "damaged: not a batch document"
        if problem is not None:
            self.load_problem = problem
            self._set_aside()
            return
        entries = raw.get("items", [])
        for entry in entries if isinstance(entries, list) else []:
            try:
                self.items.append(TapeItem.from_dict(entry))
            except (AttributeError, TypeError, ValueError):
                self.skipped_items += 1
        templates = raw.get("templates", {})
        self.templates = (
            {k: dict(v) for k, v in templates.items() if isinstance(v, dict)} if isinstance(templates, dict) else {}
        )
        settings = raw.get("capture_settings", {})
        self.capture_settings = dict(settings) if isinstance(settings, dict) else {}
        numbering = raw.get("numbering", {}) if isinstance(raw.get("numbering"), dict) else {}
        if isinstance(numbering.get("prefix"), str):
            self.prefix = numbering["prefix"]
        if isinstance(numbering.get("width"), int):
            self.width = numbering["width"]
        default = raw.get("default_template")
        self.default_template = default if isinstance(default, str) else None
        # A step cannot still be running after a restart: put it back in the queue.
        for item in self.items:
            for step in STEPS:
                if getattr(item, step) == RUNNING:
                    setattr(item, step, PENDING)

    def _set_aside(self) -> None:
        """Keep a damaged batch file for inspection instead of overwriting it."""
        stamp = time.strftime("%Y%m%dT%H%M%S")
        target = self.path.with_name(f"{BATCH_FILE}.damaged-{stamp}")
        number = 1
        while target.exists():
            number += 1
            target = self.path.with_name(f"{BATCH_FILE}.damaged-{stamp}-{number}")
        try:
            os.replace(self.path, target)
            self.damaged_copy = target
        except OSError:
            self.damaged_copy = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA,
            "schema_version": SCHEMA_VERSION,
            "numbering": {"prefix": self.prefix, "width": self.width},
            "default_template": self.default_template,
            "capture_settings": self.capture_settings,
            "templates": self.templates,
            "items": [asdict(item) for item in self.items],
        }

    def save(self) -> None:
        atomic_write_json(self.path, self.to_dict())

    # ---------------------------------------------------------------- queue
    def item(self, item: TapeItem | str) -> TapeItem:
        """Look an item up by object or id; raises KeyError when it is not in the batch."""
        wanted = item.id if isinstance(item, TapeItem) else item
        for candidate in self.items:
            if candidate.id == wanted:
                return candidate
        raise KeyError(f"No such tape in the batch: {wanted}")

    def queued(self) -> list[TapeItem]:
        return [item for item in self.items if item.state == QUEUED]

    def names(self) -> list[str]:
        return [item.name for item in self.items]

    def set_numbering(self, prefix: str = "Tape-", width: int = 3) -> None:
        if not prefix or "/" in prefix or "\\" in prefix or width < 1:
            raise ValueError("Numbering needs a prefix without slashes and a width of at least 1.")
        self.prefix, self.width = prefix, width
        self.save()

    def next_tape_name(self) -> str:
        """Next automatic name, never one used by a folder or by anything in the batch."""
        return next_tape_name(self.root, self.prefix, self.width, also=self._all_names())

    def _all_names(self) -> list[str]:
        names = self.names()
        names += [Path(item.folder).name for item in self.items if item.folder]
        return names

    def add(
        self, name: str | None = None, template: str | None = None, metadata: dict[str, Any] | None = None
    ) -> TapeItem:
        """Queue a tape.  With no name it gets the next automatic number."""
        if template is not None and template not in self.templates:
            raise KeyError(f"No such metadata template: {template}")
        name = (name or "").strip() or self.next_tape_name()
        if any(existing.name.casefold() == name.casefold() for existing in self.items):
            raise ValueError(f"A tape called {name!r} is already in this batch.")
        item = TapeItem(name=name, template=template, metadata=dict(metadata or {}))
        self.items.append(item)
        self.save()
        return item

    def add_many(self, names: Iterable[str], template: str | None = None) -> list[TapeItem]:
        return [self.add(name, template) for name in names if name.strip()]

    def add_numbered(self, count: int, template: str | None = None) -> list[TapeItem]:
        return [self.add(None, template) for _ in range(count)]

    def remove(self, item: TapeItem | str) -> None:
        """Take a tape out of the queue.  Only tapes that have not been recorded can go."""
        found = self.item(item)
        if found.state != QUEUED:
            raise ValueError("Only tapes still waiting in the queue can be removed from it.")
        self.items.remove(found)
        self.save()

    def clear_finished(self) -> list[TapeItem]:
        """Drop fully finished tapes from the list.  Their folders are untouched."""
        finished = [
            item for item in self.items if item.state == RECORDED and all(getattr(item, step) == DONE for step in STEPS)
        ]
        self.items = [item for item in self.items if item not in finished]
        if finished:
            self.save()
        return finished

    def rename(self, item: TapeItem | str, name: str) -> None:
        found = self.item(item)
        name = name.strip()
        if not name:
            raise ValueError("A tape needs a name.")
        if found.state != QUEUED:
            raise ValueError("A tape that has started recording is renamed in the library, not in the queue.")
        if any(other is not found and other.name.casefold() == name.casefold() for other in self.items):
            raise ValueError(f"A tape called {name!r} is already in this batch.")
        found.name = name
        self.save()

    def move(self, item: TapeItem | str, position: int) -> None:
        """Reorder: put the item at ``position`` in the list (clamped to the ends)."""
        found = self.item(item)
        self.items.remove(found)
        self.items.insert(max(0, min(position, len(self.items))), found)
        self.save()

    # ------------------------------------------------------------ templates
    def save_template(self, name: str, fields: dict[str, Any], default: bool = False) -> None:
        name = name.strip()
        if not name:
            raise ValueError("A template needs a name.")
        # Identity belongs to one tape and must never be copied by a template.
        self.templates[name] = {k: v for k, v in fields.items() if k not in ("tape_id", "part", "related_parts")}
        if default:
            self.default_template = name
        self.save()

    def delete_template(self, name: str) -> None:
        self.templates.pop(name, None)
        if self.default_template == name:
            self.default_template = None
        for item in self.items:
            if item.template == name:
                item.template = None
        self.save()

    def apply_template(self, name: str | None, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
        """A fresh metadata dict: the template's fields with ``overrides`` on top."""
        if name is not None and name not in self.templates:
            raise KeyError(f"No such metadata template: {name}")
        result = _copy(self.templates[name]) if name is not None else {}
        result.update(_copy(overrides or {}))
        return result

    # ----------------------------------------------------- capture settings
    def remember_capture_settings(self, settings: dict[str, Any]) -> None:
        self.capture_settings = _copy(settings)
        self.save()

    # ------------------------------------------------------------ recording
    def prepare_next(self, auto_number: bool = True) -> PreparedRecording | None:
        """Describe the next recording: its folder, prefilled metadata and settings.

        Takes the first queued tape.  With an empty queue and ``auto_number`` it
        queues the next numbered tape; otherwise it returns None.  No folder or
        file for the recording is created.
        """
        waiting = self.queued()
        if waiting:
            item = waiting[0]
        elif auto_number:
            item = self.add()
        else:
            return None
        return self.prepare(item)

    def prepare(self, item: TapeItem | str) -> PreparedRecording:
        found = self.item(item)
        if found.state not in (QUEUED, INTERRUPTED):
            raise ValueError(f"{found.name} has already been recorded or is recording now.")
        folder = self._free_folder(found)
        tape = self.apply_template(found.template or self.default_template, found.metadata)
        tape.setdefault("label", self._label(found))
        tape["tape_id"] = found.tape_id
        tape["digitisation_date"] = self._today().isoformat()
        tape.update(self.part_metadata(found, folder.name))
        return PreparedRecording(found.id, found.name, folder, tape, _copy(self.capture_settings))

    def _label(self, item: TapeItem) -> str:
        return _PART.sub("", item.name) if item.part > 1 else item.name

    def _free_folder(self, item: TapeItem) -> Path:
        """A folder path that does not exist and that no other tape in the batch has claimed."""
        claimed = {Path(other.folder).name.casefold() for other in self.items if other.folder and other is not item}
        base = safe_folder_name(item.name)
        candidate, number = base, 1
        while candidate.casefold() in claimed or os.path.lexists(self.root / candidate):
            number += 1
            candidate = f"{base}-{number}"
        return self.root / candidate

    def mark_started(self, item: TapeItem | str, folder: Path | str) -> TapeItem:
        """Recording has begun in ``folder``."""
        found = self.item(item)
        if found.state not in (QUEUED, INTERRUPTED):
            raise ValueError(f"{found.name} cannot start recording from the state {found.state!r}.")
        found.state = RECORDING
        found.folder = str(folder)
        found.started = _now()
        found.finished = None
        self.save()
        return found

    def mark_recorded(
        self,
        item: TapeItem | str,
        duration_seconds: float | None = None,
        stopped_early: bool = False,
        folder: Path | str | None = None,
    ) -> TapeItem:
        """Recording finished.  The follow-up steps become pending; none of them blocks the next tape."""
        found = self.item(item)
        if folder is not None:
            found.folder = str(folder)
        if found.folder is None:
            raise ValueError("A recorded tape needs its session folder.")
        found.state = RECORDED
        found.duration_seconds = duration_seconds
        found.stopped_early = stopped_early
        found.finished = _now()
        for step in STEPS:
            if getattr(found, step) == NOT_STARTED:
                setattr(found, step, PENDING)
        self.save()
        return found

    def mark_interrupted(self, item: TapeItem | str, reason: str = "") -> TapeItem:
        """Recording was cut short by a failure.  Whatever survived stays where it is."""
        found = self.item(item)
        found.state = INTERRUPTED
        found.finished = _now()
        if reason:
            found.notes["recording"] = reason
        self.save()
        return found

    def can_start_next(self) -> bool:
        """True unless a recording is in progress.  Pending verification never blocks."""
        return not any(item.state == RECORDING for item in self.items)

    # ---------------------------------------------------------------- parts
    def parts_of(self, tape_id: str) -> list[TapeItem]:
        return sorted((item for item in self.items if item.tape_id == tape_id), key=lambda item: item.part)

    def prepare_part(self, tape_item: TapeItem | str) -> PreparedRecording:
        """Queue and prepare one more part of the same physical tape (``<name>-part-02`` ...)."""
        original = self.item(tape_item)
        parts = self.parts_of(original.tape_id)
        first = parts[0]
        base = _PART.sub("", first.name)
        number = max(part.part for part in parts) + 1
        name = f"{base}-part-{number:02d}"
        while any(other.name.casefold() == name.casefold() for other in self.items) or os.path.lexists(
            self.root / safe_folder_name(name)
        ):
            number += 1
            name = f"{base}-part-{number:02d}"
        item = TapeItem(
            name=name, tape_id=first.tape_id, part=number, template=first.template, metadata=_copy(first.metadata)
        )
        self.items.insert(self.items.index(parts[-1]) + 1, item)
        self.save()
        return self.prepare(item)

    def part_metadata(self, item: TapeItem | str, own_folder: str | None = None) -> dict[str, Any]:
        """The part fields for an item's tape.json, computed from the batch so all parts agree."""
        found = self.item(item)
        parts = self.parts_of(found.tape_id)

        def folder_name(part: TapeItem) -> str:
            if part is found and own_folder:
                return own_folder
            return Path(part.folder).name if part.folder else safe_folder_name(part.name)

        return {
            "tape_id": found.tape_id,
            "part": found.part,
            "part_count": len(parts),
            "related_parts": [folder_name(part) for part in parts if part is not found],
        }

    # ------------------------------------------------------ follow-up steps
    def set_step(self, item: TapeItem | str, step: str, state: str, detail: str = "") -> TapeItem:
        """Record progress of verification, conversion or backup for one tape."""
        if step not in STEPS:
            raise ValueError(f"Unknown step: {step}")
        if state not in STEP_STATES:
            raise ValueError(f"Unknown state: {state}")
        found = self.item(item)
        setattr(found, step, state)
        if detail:
            found.notes[step] = detail
        elif state in (DONE, RUNNING, PENDING):
            found.notes.pop(step, None)
        self.save()
        return found

    def _plan(self, step: str, retry_failed: bool, **extra: Any) -> list[dict[str, Any]]:
        wanted = (PENDING, FAILED) if retry_failed else (PENDING,)
        jobs = []
        for item in self.items:
            if item.state != RECORDED or item.folder is None or getattr(item, step) not in wanted:
                continue
            paths = SessionPaths(item.folder)
            jobs.append(
                {
                    "kind": step,
                    "item_id": item.id,
                    "name": item.name,
                    "session": str(paths.root),
                    "master": str(paths.master),
                    "master_exists": paths.master.exists(),
                    **extra,
                }
            )
        return jobs

    def plan_verification(self, retry_failed: bool = False) -> list[dict[str, Any]]:
        """Jobs for every recorded tape still waiting to be verified."""
        return self._plan("verification", retry_failed)

    def plan_conversion(self, preset: str, retry_failed: bool = False) -> list[dict[str, Any]]:
        """Jobs to make a viewing copy of every recorded tape that has none yet."""
        return self._plan("conversion", retry_failed, preset=preset)

    def plan_backup(self, destination: Path | str, retry_failed: bool = False) -> list[dict[str, Any]]:
        """Jobs to copy every recorded tape not yet backed up into ``destination``."""
        jobs = self._plan("backup", retry_failed)
        for job in jobs:
            job["destination"] = str(Path(destination) / Path(job["session"]).name)
        return jobs

    def run_jobs(self, jobs: Iterable[dict[str, Any]], runner: Callable[[dict[str, Any]], Any]) -> list[dict[str, Any]]:
        """Run planned jobs one at a time through ``runner`` and record each outcome.

        ``runner(job)`` returns True/False, or a dict with ``ok`` and an optional
        ``detail``.  An exception counts as a failure of that job only.
        """
        results = []
        for job in jobs:
            step = job["kind"]
            try:
                self.set_step(job["item_id"], step, RUNNING)
            except KeyError:
                continue
            try:
                outcome = runner(job)
            except Exception as error:  # noqa: BLE001 - one failed job must not stop the batch
                outcome = {"ok": False, "detail": str(error) or type(error).__name__}
            if isinstance(outcome, dict):
                ok, detail = bool(outcome.get("ok")), str(outcome.get("detail") or "")
            else:
                ok, detail = bool(outcome), ""
            self.set_step(job["item_id"], step, DONE if ok else FAILED, detail)
            results.append({**job, "ok": ok, "detail": detail})
        return results

    # -------------------------------------------------------------- summary
    def summary(self) -> dict[str, Any]:
        """Counts plus plain-language lines describing the whole batch."""
        recorded = [item for item in self.items if item.state == RECORDED]
        durations = [item.duration_seconds for item in recorded if item.duration_seconds is not None]
        counts = {
            "total": len(self.items),
            "queued": sum(item.state == QUEUED for item in self.items),
            "recording": sum(item.state == RECORDING for item in self.items),
            "recorded": len(recorded),
            "interrupted": sum(item.state == INTERRUPTED for item in self.items),
            "stopped_early": sum(item.stopped_early for item in recorded),
            "awaiting_verification": sum(item.verification in (PENDING, RUNNING) for item in recorded),
            "verified": sum(item.verification == DONE for item in recorded),
            "verification_failed": sum(item.verification == FAILED for item in recorded),
            "converted": sum(item.conversion == DONE for item in recorded),
            "conversion_failed": sum(item.conversion == FAILED for item in recorded),
            "backed_up": sum(item.backup == DONE for item in recorded),
            "backup_failed": sum(item.backup == FAILED for item in recorded),
        }
        counts["failed"] = sum(
            item.state == INTERRUPTED or any(getattr(item, step) == FAILED for step in STEPS) for item in self.items
        )
        total = sum(durations) if durations else None
        lines = [
            f"{_tapes(counts['recorded'])} recorded of {counts['total']}.",
            f"{_tapes(counts['queued'])} still in the queue.",
        ]
        if counts["recording"]:
            lines.append(f"{_tapes(counts['recording'])} recording now.")
        if total is not None:
            note = "" if len(durations) == len(recorded) else f" (length known for {len(durations)} of {len(recorded)})"
            lines.append(f"Total recorded: {_clock(total)}{note}.")
        if recorded:
            lines.append(
                f"Verified {counts['verified']}, awaiting verification {counts['awaiting_verification']}, "
                f"converted {counts['converted']}, backed up {counts['backed_up']}."
            )
        problems = []
        for item in self.items:
            if item.state == INTERRUPTED:
                problems.append(f"{item.name}: recording interrupted")
            problems += [f"{item.name}: {step} failed" for step in STEPS if getattr(item, step) == FAILED]
        if problems:
            lines.append("Needs attention: " + "; ".join(problems) + ".")
        return {
            "counts": counts,
            "total_recorded_seconds": total,
            "problems": problems,
            "lines": lines,
            "text": "\n".join(lines),
        }


def _tapes(count: int) -> str:
    return f"{count} tape" if count == 1 else f"{count} tapes"


def _clock(seconds: float) -> str:
    whole = round(seconds)
    return f"{whole // 3600}:{whole % 3600 // 60:02d}:{whole % 60:02d}"


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _copy(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _copy(inner) for key, inner in value.items()}
    if isinstance(value, list):
        return [_copy(inner) for inner in value]
    return value
