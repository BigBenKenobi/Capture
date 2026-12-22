"""Check a session's files against its checksum manifest and keep a history.

This is the archival check: has a stored file changed since it was
checksummed? It is separate from the capture content audit, which asks whether
the master faithfully holds what the capture device delivered.
"""

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import history
from ._io import FileChanged, hash_file, utc_now
from .manifest import MANIFEST_NAME, MASTER_PATTERN, read_manifest, role_of

OK, MODIFIED, MISSING, UNREADABLE = "ok", "modified", "missing", "unreadable"


@dataclass
class FileResult:
    path: str
    role: str
    status: str
    expected: str
    actual: str | None = None
    size: int | None = None
    detail: str | None = None


@dataclass
class VerifyResult:
    location: str
    started_at: str
    finished_at: str | None = None
    files: list = field(default_factory=list)
    unlisted_masters: list = field(default_factory=list)
    history_recorded: bool = False

    @property
    def problems(self):
        return [item for item in self.files if item.status != OK]

    @property
    def passed(self):
        return bool(self.files) and not self.problems

    @property
    def result(self):
        return "passed" if self.passed else "failed"

    def summary(self):
        if self.passed:
            text = f"All {len(self.files)} checksummed files are unchanged."
        else:
            text = "; ".join(f"{item.path} ({item.role}) is {item.status}" for item in self.problems)
        if self.unlisted_masters:
            text += " Not yet checksummed: " + ", ".join(self.unlisted_masters) + "."
        return text


def check_file(root, name, expected, on_bytes=None, cancelled=None, from_storage=False):
    """Compare one file under ``root`` with its expected SHA-256."""
    path = Path(root) / name
    item = FileResult(name, role_of(name), OK, expected)
    if path.is_symlink() or not path.is_file():
        item.status = MISSING
        return item
    try:
        item.actual, item.size = hash_file(path, on_bytes, cancelled, from_storage)
    except FileChanged as error:
        item.status, item.detail = MODIFIED, str(error)
    except OSError as error:
        item.status, item.detail = UNREADABLE, str(error)
    else:
        if item.actual != expected:
            item.status = MODIFIED
    return item


def verify_files(root, entries, on_bytes=None, cancelled=None, from_storage=False):
    """Check every manifest entry under ``root``; returns an unrecorded result."""
    root = Path(root)
    result = VerifyResult(str(root.resolve()), utc_now())
    for name in sorted(entries, key=lambda n: (role_of(n) != "master", n)):
        result.files.append(check_file(root, name, entries[name], on_bytes, cancelled, from_storage))
    result.unlisted_masters = sorted(p.name for p in root.glob(MASTER_PATTERN) if p.is_file() and p.name not in entries)
    result.finished_at = utc_now()
    return result


def event_for(result, kind="verify", **extra):
    return {
        "kind": kind,
        "at": result.finished_at,
        "started_at": result.started_at,
        "location": result.location,
        "result": result.result,
        "summary": result.summary(),
        "files": [{k: v for k, v in asdict(item).items() if v is not None} for item in result.files],
        "unlisted_masters": result.unlisted_masters,
        **extra,
    }


def verify_session(session, record=True, on_bytes=None, cancelled=None, from_storage=False):
    """Verify a session (or a backup copy of one) against its own manifest.

    Raises ``ManifestMissing`` when no checksums exist yet. Problems are
    reported in the result, not raised. The outcome is appended to the
    verification history unless ``record`` is false or the storage is read-only.
    """
    session = Path(session)
    result = verify_files(session, read_manifest(session), on_bytes, cancelled, from_storage)
    if record:
        result.history_recorded = history.try_append(session, event_for(result)) is not None
    return result


def total_bytes(session, entries=None):
    """Bytes a verification will read, for progress displays."""
    session = Path(session)
    entries = read_manifest(session) if entries is None else entries
    return sum((session / name).stat().st_size for name in entries if (session / name).is_file())


def last_verification(session, location=None):
    """The latest completed check of the session's own files, or of a backup at ``location``."""
    target = str(Path(location or session).resolve())
    for event in reversed(history.events(session)):
        if event.get("result") not in ("passed", "failed"):
            continue
        kind = event.get("kind")
        if location is None and kind == "verify" and event.get("location") == target:
            return event
        if location is not None and kind in ("backup", "backup-verify") and event.get("destination") == target:
            return event
    return None


def verification_due(session, max_age, now=None):
    """True when the session's own files have not passed a check within ``max_age``.

    A session without a manifest is not due: it needs checksums first.
    """
    if not (Path(session) / MANIFEST_NAME).is_file():
        return False
    event = last_verification(session)
    if event is None or event.get("result") != "passed":
        return True
    checked = datetime.fromisoformat(event["at"])
    return (now or datetime.now(UTC)) - checked > (
        max_age if isinstance(max_age, timedelta) else timedelta(days=max_age)
    )


def find_sessions(library):
    """Session folders directly under ``library`` that hold a master or a manifest."""
    library = Path(library)
    return sorted(
        path
        for path in library.iterdir()
        if path.is_dir() and ((path / MANIFEST_NAME).is_file() or any(path.glob(MASTER_PATTERN)))
    )
