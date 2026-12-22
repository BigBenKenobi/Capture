"""Append-only record of archival checksum events for one session.

Stored in ``reports/verification-history.json``. Every event written here is
tagged ``"mechanism": "archival-checksum"`` so that other verification
mechanisms (such as the capture content audit) can keep their own events in
the same file without being confused with these. Events from other mechanisms
are preserved untouched.
"""

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path

from ._io import application_version, atomic_write_bytes

HISTORY_PATH = Path("reports") / "verification-history.json"
SCHEMA_VERSION = 1
MECHANISM = "archival-checksum"


def _empty():
    return {"schema_version": SCHEMA_VERSION, "events": []}


def load_history(session):
    """Return the history document; a missing file is an empty history.

    Raises ``ValueError`` if the file exists but is damaged. Use
    :func:`append_event` to keep going: it sets the damaged file aside.
    """
    path = Path(session) / HISTORY_PATH
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _empty()
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"{path} is damaged: {error}") from None
    if not isinstance(document, dict) or not isinstance(document.get("events"), list):
        raise ValueError(f"{path} is damaged: not a history document")
    return document


def events(session, kind=None):
    """This mechanism's events, oldest first. A damaged history reads as empty."""
    try:
        document = load_history(session)
    except ValueError:
        return []
    return [
        event
        for event in document["events"]
        if isinstance(event, dict)
        and event.get("mechanism") == MECHANISM
        and (kind is None or event.get("kind") == kind)
    ]


def _write(session, document):
    path = Path(session) / HISTORY_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(path, (json.dumps(document, indent=2) + "\n").encode("utf-8"))


def _load_or_set_aside(session):
    try:
        return load_history(session)
    except ValueError as error:
        path = Path(session) / HISTORY_PATH
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        aside = path.with_name(f"{path.name}.damaged-{stamp}-{uuid.uuid4().hex[:6]}")
        path.rename(aside)  # Kept for inspection; never deleted.
        document = _empty()
        document["events"].append(
            {
                "id": uuid.uuid4().hex,
                "mechanism": MECHANISM,
                "kind": "history-reset",
                "at": datetime.now(UTC).isoformat(timespec="seconds"),
                "result": "failed",
                "detail": f"{error}; the damaged file was kept as {aside.name}",
            }
        )
        return document


def append_event(session, event):
    """Add one event and return it as stored."""
    document = _load_or_set_aside(session)
    stored = {"id": uuid.uuid4().hex, "mechanism": MECHANISM, "application_version": application_version(), **event}
    document["events"].append(stored)
    _write(session, document)
    return stored


def try_append(session, event):
    """Like :func:`append_event`, but read-only or failing storage returns ``None``.

    Checking a backup on write-protected media must still report its result.
    """
    try:
        return append_event(session, event)
    except OSError:
        return None


def merge_into(target, source):
    """Copy events from ``source``'s history that ``target`` does not have yet."""
    try:
        incoming = load_history(source)["events"]
    except ValueError:
        return
    document = _load_or_set_aside(target)
    known = {event.get("id") for event in document["events"] if isinstance(event, dict)}
    fresh = [event for event in incoming if isinstance(event, dict) and event.get("id") and event["id"] not in known]
    if fresh or not (Path(target) / HISTORY_PATH).exists():
        document["events"] = sorted(document["events"] + fresh, key=lambda e: str(e.get("at", "")))
        _write(target, document)
