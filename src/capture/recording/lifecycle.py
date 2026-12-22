"""Keep a session's stored states in step with what the recorder is doing.

The engine and the app window call these at four moments: when a session folder is
created, when the capture stops, when the post-capture check starts and when it ends.
Nothing here may ever stop or fail a recording: a state that cannot be written is
reported back as a warning string and the capture carries on.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from ..metadata import schema
from ..metadata.atomic import write_json_atomic
from ..metadata.session import (
    STATE_KEY,
    integrity_state_from_report,
    load_session,
    recording_state_from_report,
    save_state,
    signal_state_from_report,
)
from ..metadata.states import IntegrityState, SessionState, SignalQualityState

PathLike = str | os.PathLike[str]


def new_session_document(document: dict[str, Any]) -> dict[str, Any]:
    """The first session.json: the engine's own record plus schema version and states."""
    return schema.stamp(schema.SESSION, {**document, STATE_KEY: SessionState().to_dict()})


def stamp_report(report: dict[str, Any]) -> dict[str, Any]:
    """Mark a verification report with its schema version (same dictionary, updated in place)."""
    report[schema.SCHEMA_KEY] = schema.CURRENT[schema.REPORT]
    return report


def _apply(folder: PathLike, reason: str, **changes: Any) -> str | None:
    try:
        record = load_session(folder, live=True)
        save_state(folder, record.state.change(reason=reason, **changes))
    except (OSError, ValueError) as error:
        return f"Could not update the session state ({error})."
    return None


def recording_finished(folder: PathLike, report: dict[str, Any], requested_duration: float | None) -> str | None:
    """The capture has stopped: record how it ended. Integrity stays pending."""
    state = recording_state_from_report(report, requested_duration)
    stop = report.get("stop")
    reason = str(stop.get("reason") or "") if isinstance(stop, dict) else ""
    return _apply(folder, reason or "capture ended", recording=state)


def checking_started(folder: PathLike) -> str | None:
    return _apply(folder, "post-capture check started", integrity=IntegrityState.CHECKING)


def checking_finished(folder: PathLike, report: dict[str, Any]) -> str | None:
    """The post-capture check has ended: record integrity and any signal warnings."""
    changes: dict[str, Any] = {
        "integrity": integrity_state_from_report(report, has_master=(Path(folder) / "master.mkv").is_file())
    }
    signal = signal_state_from_report(report)
    if signal is not SignalQualityState.UNKNOWN:
        changes["signal_quality"] = signal
    return _apply(folder, "post-capture check finished", **changes)


def write_tape(folder: PathLike, document: dict[str, Any]) -> None:
    """Write tape.json atomically with its schema version."""
    write_json_atomic(Path(folder) / "tape.json", schema.stamp(schema.TAPE, document))
