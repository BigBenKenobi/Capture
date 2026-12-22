"""The recording state model.

Five independent questions are tracked for every recording, so that one answer can never
hide another:

* ``RecordingState``      Did the recording run to its intended end?
* ``IntegrityState``      Does the saved master match what was captured?
* ``SignalQualityState``  Were signal problems seen during the capture?
* ``PhysicalSyncState``   Has picture/sound sync been measured on the physical source?
* ``ArchiveState``        Is there a verified backup?

An intentional early stop can pass integrity verification and still be "stopped early".
A recording that was ever interrupted or recovered keeps that fact in its history.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import Enum, StrEnum
from typing import Any, TypeVar


class _State(StrEnum):
    @property
    def label(self) -> str:
        """Text for the user interface."""
        return _LABELS[self]


class RecordingState(_State):
    RECORDING = "recording"
    COMPLETE = "complete"
    STOPPED_EARLY = "stopped_early"
    INTERRUPTED = "interrupted"
    RECOVERED = "recovered"


class IntegrityState(_State):
    PENDING = "pending"
    CHECKING = "checking"
    PASSED = "passed"
    FAILED = "failed"
    INCONCLUSIVE = "inconclusive"


class SignalQualityState(_State):
    UNKNOWN = "unknown"
    CLEAN = "clean"
    WARNINGS = "warnings"
    SEVERE = "severe_problems"


class PhysicalSyncState(_State):
    UNVERIFIED = "unverified"
    VERIFIED = "verified"
    CORRECTION_REQUIRED = "correction_required"


class ArchiveState(_State):
    LOCAL_ONLY = "local_only"
    BACKUP_PENDING = "backup_pending"
    BACKED_UP = "backed_up"
    VERIFIED = "verified"
    VERIFICATION_FAILED = "verification_failed"


_LABELS: dict[Enum, str] = {
    RecordingState.RECORDING: "Recording",
    RecordingState.COMPLETE: "Complete",
    RecordingState.STOPPED_EARLY: "Stopped early",
    RecordingState.INTERRUPTED: "Interrupted",
    RecordingState.RECOVERED: "Recovered",
    IntegrityState.PENDING: "Not checked yet",
    IntegrityState.CHECKING: "Checking",
    IntegrityState.PASSED: "Checks passed",
    IntegrityState.FAILED: "Checks failed",
    IntegrityState.INCONCLUSIVE: "Check inconclusive",
    SignalQualityState.UNKNOWN: "Signal not assessed",
    SignalQualityState.CLEAN: "Signal clean",
    SignalQualityState.WARNINGS: "Signal warnings",
    SignalQualityState.SEVERE: "Severe signal problems",
    PhysicalSyncState.UNVERIFIED: "Sync unverified",
    PhysicalSyncState.VERIFIED: "Sync verified",
    PhysicalSyncState.CORRECTION_REQUIRED: "Sync correction required",
    ArchiveState.LOCAL_ONLY: "Local only",
    ArchiveState.BACKUP_PENDING: "Backup pending",
    ArchiveState.BACKED_UP: "Backed up",
    ArchiveState.VERIFIED: "Backup verified",
    ArchiveState.VERIFICATION_FAILED: "Backup verification failed",
}

# Recording states that mean the capture did not end the way the operator intended.
_DISRUPTED = (RecordingState.INTERRUPTED, RecordingState.RECOVERED)

# A recording that was interrupted can only ever become "recovered"; it can never be
# relabelled as a clean, uninterrupted capture.
_RECORDING_TRANSITIONS: dict[RecordingState, tuple[RecordingState, ...]] = {
    RecordingState.RECORDING: (
        RecordingState.COMPLETE,
        RecordingState.STOPPED_EARLY,
        RecordingState.INTERRUPTED,
    ),
    RecordingState.COMPLETE: (),
    RecordingState.STOPPED_EARLY: (),
    RecordingState.INTERRUPTED: (RecordingState.RECOVERED,),
    RecordingState.RECOVERED: (RecordingState.INTERRUPTED,),
}


class StateTransitionError(ValueError):
    """A change that would misrepresent a recording's history."""


E = TypeVar("E", bound=Enum)


def parse_state(kind: type[E], value: Any, default: E) -> E:
    """Read a stored state, falling back to ``default`` for unknown or damaged values."""
    try:
        return kind(value)
    except ValueError:
        return default


def now_iso() -> str:
    return datetime.now(UTC).astimezone().isoformat(timespec="seconds")


_FIELDS: dict[str, tuple[type[_State], _State]] = {
    "recording": (RecordingState, RecordingState.RECORDING),
    "integrity": (IntegrityState, IntegrityState.PENDING),
    "signal_quality": (SignalQualityState, SignalQualityState.UNKNOWN),
    "physical_sync": (PhysicalSyncState, PhysicalSyncState.UNVERIFIED),
    "archive": (ArchiveState, ArchiveState.LOCAL_ONLY),
}


@dataclass(frozen=True)
class SessionState:
    """The five independent states of one recording, plus the history of changes."""

    recording: RecordingState = RecordingState.RECORDING
    integrity: IntegrityState = IntegrityState.PENDING
    signal_quality: SignalQualityState = SignalQualityState.UNKNOWN
    physical_sync: PhysicalSyncState = PhysicalSyncState.UNVERIFIED
    archive: ArchiveState = ArchiveState.LOCAL_ONLY
    history: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    @property
    def was_interrupted(self) -> bool:
        """True if this recording is, or ever was, interrupted or recovered."""
        if self.recording in _DISRUPTED:
            return True
        disrupted = {state.value for state in _DISRUPTED}
        return any(entry.get("field") == "recording" and entry.get("to") in disrupted for entry in self.history)

    def change(self, *, reason: str = "", at: str | None = None, **changes: _State) -> SessionState:
        """Return a copy with the given states changed and each change added to the history.

        Raises :class:`StateTransitionError` for a recording-state change that would hide an
        interruption (for example interrupted -> complete).
        """
        updated: dict[str, Any] = {}
        entries = list(self.history)
        for name, value in changes.items():
            if name not in _FIELDS:
                raise TypeError(f"Unknown state field: {name}")
            kind, _ = _FIELDS[name]
            value = kind(value)
            current = getattr(self, name)
            if value == current:
                continue
            if name == "recording" and value not in _RECORDING_TRANSITIONS[current]:
                raise StateTransitionError(f"A recording cannot change from {current.value} to {value.value}.")
            updated[name] = value
            entry = {"at": at or now_iso(), "field": name, "from": current.value, "to": value.value}
            if reason:
                entry["reason"] = reason
            entries.append(entry)
        if not updated:
            return self
        return replace(self, history=tuple(entries), **updated)

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {name: getattr(self, name).value for name in _FIELDS}
        result["history"] = [dict(entry) for entry in self.history]
        return result

    @classmethod
    def from_dict(cls, data: Any) -> SessionState:
        """Read stored states. Unknown or damaged values fall back to the cautious default."""
        if not isinstance(data, dict):
            return cls()
        values: dict[str, Any] = {
            name: parse_state(kind, data.get(name), default) for name, (kind, default) in _FIELDS.items()
        }
        history = data.get("history")
        entries = (
            tuple(dict(entry) for entry in history if isinstance(entry, dict)) if isinstance(history, list) else ()
        )
        return cls(history=entries, **values)

    def summary(self) -> str:
        """One line for lists: recording state and integrity, never merged into one verdict."""
        parts = [self.recording.label, self.integrity.label]
        if self.was_interrupted and self.recording not in _DISRUPTED:
            parts.insert(1, "was interrupted")
        if self.signal_quality not in (SignalQualityState.UNKNOWN, SignalQualityState.CLEAN):
            parts.append(self.signal_quality.label)
        return "  ·  ".join(parts)
