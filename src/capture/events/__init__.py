"""Quality events: one shared record of everything notable that happened in a recording.

The on-disk format is agreed with the recording-reliability detectors, which write
``<session>/evidence/signal-events.json``::

    {"schema": "capture.signal-events", "schema_version": 1, "timebase": "master",
     "events": [{"id": "...", "kind": "signal_loss", "start": 12.5, "end": 14.0,
                 "severity": "warning", "source": "detector", "confidence": 0.9,
                 "message": "...", "detail": {"certainty": "suspected"}}]}

``start`` and ``end`` are seconds on the master timeline (relative to the first video
frame). ``end`` is ``None`` while a condition is still open, and equals ``start`` for an
instantaneous event. A disturbance is one interval event; its ``end`` is the recovery.
A file without ``"timebase": "master"`` carries capture-clock times that are only
approximately on the master timeline.

Reading is deliberately tolerant: unknown kinds, unknown fields and damaged entries never
make a session unreadable. Unknown fields survive a load/save round trip.
"""

from __future__ import annotations

import csv
import io
import json
import os
import uuid
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from capture.metadata.atomic import write_json_atomic as _write_json_atomic

SCHEMA = "capture.signal-events"
SCHEMA_VERSION = 1

SEVERITIES = ("info", "warning", "severe")

# kind -> label shown to people. Unknown kinds are displayed by their raw name.
KINDS = {
    "signal_loss": "Signal loss",
    "signal_recovery": "Signal recovery",
    "blank_video": "Blank picture",
    "blue_screen": "Blue screen",
    "frozen_video": "Frozen picture",
    "audio_silence": "Audio silence",
    "audio_missing": "Audio missing",
    "audio_clipping": "Audio clipping",
    "timestamp_discontinuity": "Timestamp discontinuity",
    "repeated_frames": "Suspected repeated footage",
    "missing_frames": "Missing frames",
    "write_stall": "Master write stall",
    "capture_interruption": "Capture interruption",
    "recovered_section": "Recovered section",
    "sync_discontinuity": "Audio sync jump",
    "end_of_tape": "End-of-tape detection",
    "bookmark": "Bookmark",
}

# Kinds whose end is a recovery worth showing on the timeline as its own marker.
DISTURBANCES = frozenset(
    {
        "signal_loss",
        "blank_video",
        "blue_screen",
        "frozen_video",
        "audio_missing",
        "write_stall",
        "capture_interruption",
    }
)

EVIDENCE_FILE = "signal-events.json"
ANALYSIS_FILE = "quality-events.json"
MONITOR_FILE = "end-of-tape-events.json"
BOOKMARK_FILE = "bookmarks.json"

_KNOWN_FIELDS = ("id", "kind", "start", "end", "severity", "source", "confidence", "message", "detail")


def new_id() -> str:
    return uuid.uuid4().hex[:12]


@dataclass
class QualityEvent:
    kind: str
    start: float
    end: float | None = None
    severity: str = "info"
    source: str = ""
    confidence: float | None = None
    message: str = ""
    detail: dict[str, Any] = field(default_factory=dict)
    id: str = field(default_factory=new_id)
    extra: dict[str, Any] = field(default_factory=dict, repr=False)  # Unknown fields, kept verbatim.

    @property
    def label(self) -> str:
        return KINDS.get(self.kind, self.kind.replace("_", " ").capitalize())

    @property
    def ongoing(self) -> bool:
        return self.end is None

    @property
    def duration(self) -> float | None:
        return None if self.end is None else max(0.0, self.end - self.start)

    @property
    def certainty(self) -> str:
        """``proven`` or ``suspected``; anything not explicitly proven is only suspected."""
        value = self.detail.get("certainty")
        return "proven" if value == "proven" else "suspected"

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.extra,
            "id": self.id,
            "kind": self.kind,
            "start": self.start,
            "end": self.end,
            "severity": self.severity,
            "source": self.source,
            "confidence": self.confidence,
            "message": self.message,
            "detail": self.detail,
        }

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> QualityEvent:
        """Build an event from stored JSON. Raises ``ValueError`` when it cannot be placed in time."""
        if not isinstance(value, dict):
            raise ValueError("event is not an object")
        try:
            start = float(value["start"])
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("event has no usable start time") from error
        if start != start or start in (float("inf"), float("-inf")):
            raise ValueError("event start time is not finite")
        end = value.get("end")
        try:
            end = None if end is None else float(end)
        except (TypeError, ValueError):
            end = None
        if end is not None and (end != end or end < start):
            end = start if end == end else None
        severity = value.get("severity")
        confidence = value.get("confidence")
        try:
            confidence = None if confidence is None else min(1.0, max(0.0, float(confidence)))
        except (TypeError, ValueError):
            confidence = None
        detail = value.get("detail")
        return cls(
            kind=str(value.get("kind") or "unknown"),
            start=start,
            end=end,
            severity=severity if severity in SEVERITIES else "info",
            source=str(value.get("source") or ""),
            confidence=confidence,
            message=str(value.get("message") or ""),
            detail=dict(detail) if isinstance(detail, dict) else {},
            id=str(value.get("id") or new_id()),
            extra={key: item for key, item in value.items() if key not in _KNOWN_FIELDS},
        )


@dataclass
class EventLog:
    """An ordered collection of events with tolerant loading and atomic saving."""

    events: list[QualityEvent] = field(default_factory=list)
    timebase: str | None = None  # "master" once times are exact master-timeline seconds.
    problems: list[str] = field(default_factory=list)  # What could not be read; never fatal.
    extra: dict[str, Any] = field(default_factory=dict, repr=False)

    def __iter__(self) -> Iterator[QualityEvent]:
        return iter(self.events)

    def __len__(self) -> int:
        return len(self.events)

    @property
    def approximate(self) -> bool:
        return self.timebase != "master"

    def add(self, event: QualityEvent) -> QualityEvent:
        self.events.append(event)
        self.sort()
        return event

    def extend(self, events: Iterable[QualityEvent]) -> None:
        self.events.extend(events)
        self.sort()

    def sort(self) -> None:
        self.events.sort(key=lambda event: (event.start, event.end if event.end is not None else float("inf")))

    def of_kind(self, *kinds: str) -> list[QualityEvent]:
        return [event for event in self.events if event.kind in kinds]

    def remove(self, event_id: str) -> bool:
        before = len(self.events)
        self.events = [event for event in self.events if event.id != event_id]
        return len(self.events) != before

    def to_dict(self) -> dict[str, Any]:
        document = {**self.extra, "schema": SCHEMA, "schema_version": SCHEMA_VERSION}
        if self.timebase:
            document["timebase"] = self.timebase
        document["events"] = [event.to_dict() for event in self.events]
        return document

    @classmethod
    def from_dict(cls, document: Any, origin: str = "events") -> EventLog:
        log = cls()
        if isinstance(document, list):  # A bare list of events is accepted.
            document = {"events": document}
        if not isinstance(document, dict):
            log.problems.append(f"{origin}: not an event document")
            return log
        version = document.get("schema_version", SCHEMA_VERSION)
        if isinstance(version, int) and version > SCHEMA_VERSION:
            log.problems.append(
                f"{origin}: written by a newer version (schema {version}); showing what this version understands"
            )
        timebase = document.get("timebase")
        log.timebase = timebase if isinstance(timebase, str) else None
        log.extra = {
            key: item for key, item in document.items() if key not in ("schema", "schema_version", "timebase", "events")
        }
        entries = document.get("events", [])
        if not isinstance(entries, list):
            log.problems.append(f"{origin}: 'events' is not a list")
            entries = []
        for index, entry in enumerate(entries):
            try:
                log.events.append(QualityEvent.from_dict(entry))
            except ValueError as error:
                log.problems.append(f"{origin}: event {index} skipped ({error})")
        log.sort()
        return log

    @classmethod
    def load(cls, path: str | os.PathLike) -> EventLog:
        """Read an event file. A missing or damaged file gives an empty log with ``problems`` set."""
        path = Path(path)
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls()
        except (OSError, ValueError) as error:
            log = cls()
            log.problems.append(f"{path.name}: could not be read ({error})")
            return log
        return cls.from_dict(document, path.name)

    def save(self, path: str | os.PathLike) -> None:
        write_json_atomic(path, self.to_dict())


def write_json_atomic(path: str | os.PathLike, value: Any) -> None:
    """Write JSON so a crash leaves either the old file or the new one, never a torn file."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    _write_json_atomic(path, value)


def session_file(session: str | os.PathLike, name: str) -> Path:
    """Where an evidence file lives: ``evidence/`` in new sessions, the session root in old ones."""
    session = Path(session)
    for candidate in (session / "evidence" / name, session / name):
        if candidate.exists():
            return candidate
    return session / "evidence" / name if (session / "evidence").is_dir() else session / name


@dataclass
class Marker:
    """One point on the timeline. Interval events give a start marker and, when a disturbance ends,
    a recovery marker."""

    time: float
    label: str
    severity: str
    event: QualityEvent
    recovery: bool = False


class Timeline:
    """Everything known about one recording, merged for review.

    Sources, none of which is modified by reading:

    - ``signal-events.json``: written live by the recording detectors.
    - ``quality-events.json``: written by the after-the-fact scans in ``capture.calibration.scan``.
    - ``end-of-tape-events.json``: decisions the end-of-tape monitor made while recording.
    - ``bookmarks.json``: the person's own bookmarks. This is the only file the timeline writes.
    """

    def __init__(self, session: str | os.PathLike | None = None, duration: float | None = None):
        self.session = Path(session) if session is not None else None
        self.duration = duration
        self.detected = EventLog()
        self.analysed = EventLog()
        self.monitored = EventLog()  # End-of-tape monitor decisions made while recording.
        self.bookmarks = EventLog(timebase="master")
        if self.session is not None:
            self.reload()

    def reload(self) -> None:
        self.detected = EventLog.load(session_file(self.session, EVIDENCE_FILE))
        self.analysed = EventLog.load(session_file(self.session, ANALYSIS_FILE))
        self.monitored = EventLog.load(session_file(self.session, MONITOR_FILE))
        self.bookmarks = EventLog.load(self.session / BOOKMARK_FILE)
        self.bookmarks.timebase = "master"

    @property
    def problems(self) -> list[str]:
        return self.detected.problems + self.analysed.problems + self.monitored.problems + self.bookmarks.problems

    @property
    def approximate(self) -> bool:
        """True when live-detector times are not yet exact master-timeline positions."""
        return bool(self.detected.events) and self.detected.approximate

    def events(self, kinds: Iterable[str] | None = None, minimum_severity: str = "info") -> list[QualityEvent]:
        wanted = set(kinds) if kinds is not None else None
        floor = SEVERITIES.index(minimum_severity)
        merged = [
            event
            for log in (self.detected, self.analysed, self.monitored, self.bookmarks)
            for event in log
            if (wanted is None or event.kind in wanted)
            and (event.kind == "bookmark" or SEVERITIES.index(event.severity) >= floor)
        ]
        merged.sort(key=lambda event: (event.start, event.kind))
        return merged

    def markers(self, **filters: Any) -> list[Marker]:
        result = []
        for event in self.events(**filters):
            result.append(Marker(event.start, event.label, event.severity, event))
            if event.kind in DISTURBANCES and event.end is not None and event.end > event.start:
                result.append(Marker(event.end, f"{event.label} ended (recovery)", "info", event, recovery=True))
        result.sort(key=lambda marker: marker.time)
        return result

    def summary(self) -> dict[str, Any]:
        counts: dict[str, int] = {}
        for event in self.events():
            counts[event.kind] = counts.get(event.kind, 0) + 1
        worst = max(
            (SEVERITIES.index(event.severity) for event in self.events() if event.kind != "bookmark"), default=None
        )
        return {
            "counts": counts,
            "worst_severity": None if worst is None else SEVERITIES[worst],
            # Mirrors the plan's signal quality states; "unknown" until something has looked.
            "signal_quality": (
                "unknown"
                if worst is None and not self._examined()
                else "clean"
                if worst in (None, 0)
                else "warnings"
                if worst == 1
                else "severe_problems"
            ),
        }

    def _examined(self) -> bool:
        if self.session is None:
            return bool(self.detected.events or self.analysed.events)
        return any(session_file(self.session, name).exists() for name in (EVIDENCE_FILE, ANALYSIS_FILE))

    # Navigation -----------------------------------------------------------------------------

    def seek_time(self, event: QualityEvent, preroll: float = 2.0) -> float:
        """Where to start playback to see an event arrive."""
        return max(0.0, event.start - preroll)

    def next_event(self, time: float, **filters: Any) -> QualityEvent | None:
        return next((event for event in self.events(**filters) if event.start > time + 1e-6), None)

    def previous_event(self, time: float, **filters: Any) -> QualityEvent | None:
        earlier = [event for event in self.events(**filters) if event.start < time - 1e-6]
        return earlier[-1] if earlier else None

    # Bookmarks ------------------------------------------------------------------------------

    def add_bookmark(self, time: float, note: str = "") -> QualityEvent:
        if self.session is None:
            raise RuntimeError("Bookmarks need a session folder to be saved in.")
        bookmark = QualityEvent(
            kind="bookmark",
            start=max(0.0, float(time)),
            end=max(0.0, float(time)),
            source="user",
            message=note,
            detail={"certainty": "proven"},
        )
        self.bookmarks.add(bookmark)
        self.bookmarks.save(self.session / BOOKMARK_FILE)
        return bookmark

    def remove_bookmark(self, event_id: str) -> bool:
        if self.session is None or not self.bookmarks.remove(event_id):
            return False
        self.bookmarks.save(self.session / BOOKMARK_FILE)
        return True

    # Reports --------------------------------------------------------------------------------

    def report(self, style: str = "text") -> str:
        """An event report as ``text``, ``markdown``, ``csv`` or ``json``."""
        events = self.events()
        if style == "json":
            return (
                json.dumps(
                    {
                        "schema": "capture.event-report",
                        "schema_version": 1,
                        "session": str(self.session) if self.session else None,
                        "duration_seconds": self.duration,
                        "times_approximate": self.approximate,
                        "summary": self.summary(),
                        "problems": self.problems,
                        "events": [event.to_dict() for event in events],
                    },
                    indent=2,
                )
                + "\n"
            )
        if style == "csv":
            buffer = io.StringIO()
            writer = csv.writer(buffer, lineterminator="\n")
            writer.writerow(
                [
                    "start",
                    "end",
                    "start_seconds",
                    "end_seconds",
                    "kind",
                    "label",
                    "severity",
                    "certainty",
                    "confidence",
                    "source",
                    "message",
                ]
            )
            for event in events:
                writer.writerow(
                    [
                        timecode(event.start),
                        "" if event.end is None else timecode(event.end),
                        f"{event.start:.3f}",
                        "" if event.end is None else f"{event.end:.3f}",
                        event.kind,
                        event.label,
                        event.severity,
                        event.certainty,
                        "" if event.confidence is None else f"{event.confidence:.2f}",
                        event.source,
                        event.message,
                    ]
                )
            return buffer.getvalue()
        if style not in ("text", "markdown"):
            raise ValueError(f"Unknown report style: {style}")
        summary = self.summary()
        heading = f"Quality events for {self.session.name if self.session else 'recording'}"
        lines = [f"# {heading}" if style == "markdown" else heading, ""]
        lines.append(
            f"Signal quality: {summary['signal_quality'].replace('_', ' ')}. "
            f"{len(events)} event{'s' if len(events) != 1 else ''}."
        )
        if self.approximate:
            lines.append("Live-detector times are on the capture clock and only approximately on the master timeline.")
        for problem in self.problems:
            lines.append(f"Note: {problem}")
        lines.append("")
        if style == "markdown" and events:
            lines += ["| Time | Until | Event | Severity | Certainty | Details |", "|---|---|---|---|---|---|"]
        for event in events:
            until = "ongoing" if event.end is None else "" if event.end == event.start else timecode(event.end)
            if style == "markdown":
                message = event.message.replace("|", "\\|").replace("\n", " ")
                lines.append(
                    f"| {timecode(event.start)} | {until} | {event.label} | {event.severity} | "
                    f"{event.certainty} | {message} |"
                )
            else:
                span = timecode(event.start) + (f" – {until}" if until else "")
                lines.append(
                    f"{span:<27} {event.label} [{event.severity}, {event.certainty}]"
                    + (f": {event.message}" if event.message else "")
                )
        return "\n".join(lines).rstrip() + "\n"

    def export(self, path: str | os.PathLike, style: str | None = None) -> Path:
        """Write a report next to, never over, existing files."""
        path = Path(path)
        style = style or {".json": "json", ".csv": "csv", ".md": "markdown"}.get(path.suffix.lower(), "text")
        with path.open("x", encoding="utf-8") as stream:  # "x": refuse to replace an existing report.
            stream.write(self.report(style))
        return path


def timecode(seconds: float) -> str:
    """``H:MM:SS.mmm`` for people; reports keep exact seconds alongside."""
    milliseconds = round(max(0.0, seconds) * 1000)
    hours, rest = divmod(milliseconds, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    return f"{hours}:{minutes:02d}:{rest // 1000:02d}.{rest % 1000:03d}"


def merge_intervals(spans: Iterable[tuple[float, float]], gap: float = 0.0) -> list[tuple[float, float]]:
    """Join spans that touch or lie within ``gap`` seconds of each other."""
    merged: list[tuple[float, float]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1] + gap:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged
