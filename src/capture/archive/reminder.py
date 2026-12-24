"""Which recordings are due to be re-read against their checksums.

Drives fail quietly, so a stored recording should be checked again from time to
time. A recording is due when its own files last passed a check more than a
chosen number of days ago. One that was never checked since its checksums were
made counts from the day they were made.

A recording whose last check failed is not listed here: it already shows as
failed, and reminding about it again would say nothing new. A recording
without checksums is not listed either; it needs checksums first.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import history
from .manifest import MANIFEST_NAME
from .verify import last_verification

DEFAULT_DAYS = 180


@dataclass(frozen=True)
class Due:
    path: Path
    last_confirmed: datetime  # the last passing check, or when the checksums were made
    ever_checked: bool

    def days_ago(self, now=None):
        return max(0, ((now or datetime.now(UTC)) - self.last_confirmed).days)


def _time(text):
    try:
        moment = datetime.fromisoformat(str(text))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def last_confirmed(session):
    """``(when, ever_checked)`` for a session's own files, or ``None`` when no reminder applies."""
    session = Path(session)
    manifest = session / MANIFEST_NAME
    if not manifest.is_file():
        return None
    event = last_verification(session)
    if event is not None:
        if event.get("result") != "passed":
            return None
        moment = _time(event.get("at"))
        if moment is not None:
            return moment, True
    generated = [_time(item.get("at")) for item in history.events(session, "generate")]
    generated = [moment for moment in generated if moment is not None]
    if generated:
        return max(generated), False  # the newest: a later part was checksummed then
    try:
        return datetime.fromtimestamp(manifest.stat().st_mtime, UTC), False
    except OSError:
        return None


def due_sessions(sessions, days=DEFAULT_DAYS, now=None):
    """The sessions due for a re-check, longest overdue first. ``days`` of 0 or less means never."""
    if not days or days <= 0:
        return []
    now = now or datetime.now(UTC)
    limit = timedelta(days=days)
    due = []
    for session in sessions:
        try:
            found = last_confirmed(session)
        except OSError:
            continue  # a drive that is not connected right now
        if found is not None and now - found[0] > limit:
            due.append(Due(Path(session), found[0], found[1]))
    return sorted(due, key=lambda item: (item.last_confirmed, str(item.path)))
