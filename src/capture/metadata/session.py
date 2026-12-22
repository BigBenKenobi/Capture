"""Load and update a recording session's metadata, whatever version wrote it.

A session folder is never required to be complete or undamaged. :func:`load_session` always
returns a :class:`SessionRecord`; anything missing or unreadable is listed in ``problems``
and the affected state falls back to its cautious value (not checked, unverified).

Sessions recorded before the state model existed have no stored states. Their states are
derived from ``report.json`` and ``tape.json`` each time they are loaded, and the files are
left exactly as they are.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import schema
from .atomic import read_json_checked, write_json_atomic
from .states import IntegrityState, RecordingState, SessionState, SignalQualityState, now_iso

MASTER = "master.mkv"
STATE_KEY = "state"

# Stop reasons recorded by the engine that mean the capture itself went wrong.
FAULT_REASONS = (
    "observer failure",
    "master stopped",
    "clock changed",
    "verification failure",
    "capture finished",
    # Stops requested by the recording guard: not the operator's choice.
    "disk space low",
    "storage unavailable",
)


@dataclass
class SessionRecord:
    """Everything known about one session folder. Safe to build from damaged folders."""

    folder: Path
    session: dict[str, Any] = field(default_factory=dict)
    tape: dict[str, Any] = field(default_factory=dict)
    report: dict[str, Any] = field(default_factory=dict)
    state: SessionState = field(default_factory=SessionState)
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    state_stored: bool = False

    @property
    def master(self) -> Path:
        return self.folder / MASTER

    @property
    def has_master(self) -> bool:
        return self.master.is_file()

    @property
    def name(self) -> str:
        value = self.tape.get("tape")
        return value if isinstance(value, str) and value.strip() else self.folder.name

    @property
    def errors(self) -> list[str]:
        value = self.report.get("errors")
        return [str(item) for item in value] if isinstance(value, list) else []


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _load_document(folder: Path, name: str, kind: str, record: SessionRecord, *, required: bool) -> dict[str, Any]:
    value, problem = read_json_checked(folder / name)
    if problem:
        if required or not problem.endswith("is missing"):
            record.problems.append(problem)
        return {}
    try:
        document, notes = schema.upgrade(kind, value)
    except schema.SchemaError as error:
        record.problems.append(f"{name} is damaged ({error})")
        return {}
    record.notes.extend(f"{name}: {note}" for note in notes if "newer version" in note)
    return document


def recording_state_from_report(report: dict[str, Any], requested_duration: float | None) -> RecordingState:
    """Classify how a finished capture ended, from the engine's own report."""
    stop = _mapping(report.get("stop"))
    reason = str(stop.get("reason") or "")
    faulted = (
        not report.get("clean_exit")
        or stop.get("terminated")
        or stop.get("killed")
        or reason in FAULT_REASONS
        or not reason
    )
    if faulted:
        return RecordingState.INTERRUPTED
    if requested_duration is None:
        requested_duration = report.get("requested_duration_seconds")
    try:
        duration = float(requested_duration or 0)
        captured = float(report.get("capture_seconds") or 0)
    except (TypeError, ValueError):
        return RecordingState.INTERRUPTED
    if duration and captured < duration:
        return RecordingState.STOPPED_EARLY
    return RecordingState.COMPLETE


def integrity_state_from_report(report: dict[str, Any], *, has_master: bool = True) -> IntegrityState:
    """Classify the master's integrity from a verification report.

    "Stopped before the timer" is not an integrity failure: a report whose only shortfall is
    an unfinished duration or preview test has a verified master.
    """
    if not report or "automatic_checks" not in report:
        return IntegrityState.PENDING
    if not has_master:
        return IntegrityState.INCONCLUSIVE
    if report.get("errors"):
        return IntegrityState.FAILED
    master = report.get("master")
    if not isinstance(master, dict) or "video" not in master or "audio" not in master:
        # No error was recorded, but there is no audit result either: nothing was proven.
        return IntegrityState.INCONCLUSIVE
    return IntegrityState.PASSED


def signal_state_from_report(report: dict[str, Any]) -> SignalQualityState:
    master = _mapping(report.get("master"))
    discontinuities = any(
        isinstance(master.get(track), dict) and master[track].get("discontinuities") for track in ("video", "audio")
    )
    loss = report.get("signal_loss")
    if isinstance(loss, dict) and loss.get("explained"):
        # The check found the recording complete, but the input signal dropped out while recording.
        return SignalQualityState.SEVERE
    if report.get("capture_warnings") or discontinuities:
        return SignalQualityState.WARNINGS
    return SignalQualityState.UNKNOWN


def _requested_duration(session: dict[str, Any]) -> float | None:
    arguments = session.get("arguments")
    if isinstance(arguments, dict):
        try:
            return float(arguments.get("duration") or 0)
        except (TypeError, ValueError):
            return None
    return None


def derive_state(session: dict[str, Any], report: dict[str, Any], *, has_master: bool) -> SessionState:
    """States for a session that has none stored (recorded before the state model)."""
    if report:
        recording = recording_state_from_report(report, _requested_duration(session))
    else:
        # No report was ever written: the application or machine stopped during the capture.
        recording = RecordingState.INTERRUPTED
    return SessionState(
        recording=recording,
        integrity=integrity_state_from_report(report, has_master=has_master),
        signal_quality=signal_state_from_report(report),
    )


def load_session(folder: str | os.PathLike[str], *, live: bool = False) -> SessionRecord:
    """Read a session folder. Never raises for missing or damaged metadata.

    ``live`` says the caller knows a recorder is running in this folder right now. Without
    it, a stored state of "recording" means the recorder died, and is reported as interrupted
    (the file itself is not changed here; recovery decides what to write).
    """
    folder = Path(folder)
    record = SessionRecord(folder=folder)
    record.session = _load_document(folder, "session.json", schema.SESSION, record, required=True)
    record.tape = _load_document(folder, "tape.json", schema.TAPE, record, required=False)
    record.report = _load_document(folder, "report.json", schema.REPORT, record, required=False)
    if not record.has_master:
        record.problems.append(f"{MASTER} is missing")

    stored = record.session.get(STATE_KEY)
    if isinstance(stored, dict):
        record.state_stored = True
        state = SessionState.from_dict(stored)
        if state.recording is RecordingState.RECORDING and not live:
            state = state.change(recording=RecordingState.INTERRUPTED, reason="no recorder is running for this session")
        if state.integrity is IntegrityState.CHECKING and not live:
            # The check never finished; the master is unverified, not failed.
            state = state.change(integrity=IntegrityState.PENDING, reason="the check did not finish")
        record.state = state
    else:
        record.state = derive_state(record.session, record.report, has_master=record.has_master)
    return record


def save_state(folder: str | os.PathLike[str], state: SessionState) -> None:
    """Store ``state`` in session.json, keeping every other key in the file."""
    path = Path(folder) / "session.json"
    document, problem = read_json_checked(path, {})
    if not isinstance(document, dict):
        document = {}
    if problem and not problem.endswith("is missing") and path.exists():
        # Never write over a damaged file: keep it beside the new one for inspection.
        os.replace(path, path.with_name(f"session.damaged-{now_iso().replace(':', '')}.json"))
    document[STATE_KEY] = state.to_dict()
    write_json_atomic(path, schema.stamp(schema.SESSION, document))


def update_state(
    folder: str | os.PathLike[str], *, reason: str = "", live: bool = True, **changes: Any
) -> SessionState:
    """Load a session's state, apply ``changes`` (see ``SessionState.change``) and save it."""
    record = load_session(folder, live=live)
    state = record.state.change(reason=reason, **changes)
    save_state(folder, state)
    return state
