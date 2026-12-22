"""Technical details for the clipboard, and the exported diagnostic report.

The diagnostic report is a zip file of text: versions, application logs, crash reports and
each chosen session's small metadata and log files. It never contains video or audio, and
frame-hash and packet evidence files are listed by size rather than copied.
"""

from __future__ import annotations

import json
import os
import zipfile
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

from ..metadata.session import load_session
from .logs import crash_dir, log_dir, log_file
from .versions import collect_versions, describe_versions

# Per-session files worth sending. Everything else (the master, hashes, clips) stays put.
SESSION_FILES = (
    "session.json",
    "tape.json",
    "report.json",
    "master-metadata.json",
    "capture.log",
    "decode.log",
    "observer.log",
)
SESSION_PATTERNS = ("*.convert.json", "*.convert.log")
MAX_FILE_BYTES = 2_000_000
LOG_TAIL_LINES = 40


def _tail(path: Path, limit: int | None = None) -> bytes:
    """The end of a file, at most ``limit`` bytes, with a note when it was cut."""
    limit = MAX_FILE_BYTES if limit is None else limit
    size = path.stat().st_size
    with path.open("rb") as handle:
        if size <= limit:
            return handle.read()
        handle.seek(size - limit)
        return f"[... first {size - limit} bytes omitted ...]\n".encode() + handle.read()


def _last_lines(path: Path, count: int) -> list[str]:
    try:
        return _tail(path, 200_000).decode("utf-8", errors="replace").splitlines()[-count:]
    except OSError:
        return []


def session_summary(folder: str | os.PathLike[str]) -> str:
    """Plain-text state of one session, for the clipboard and the report."""
    record = load_session(folder)
    lines = [f"Session: {record.name}", f"Folder: {record.folder}"]
    lines += [
        f"{name.replace('_', ' ').capitalize()}: {value}"
        for name, value in record.state.to_dict().items()
        if name != "history"
    ]
    if record.has_master:
        lines.append(f"Master size: {record.master.stat().st_size} bytes")
    stop = record.report.get("stop")
    if isinstance(stop, dict) and stop.get("reason"):
        lines.append(f"Stop reason: {stop['reason']}")
    for label, items in (("Error", record.errors), ("Metadata problem", record.problems), ("Note", record.notes)):
        lines += [f"{label}: {item}" for item in items]
    for entry in record.state.history:
        reason = f" ({entry['reason']})" if entry.get("reason") else ""
        lines.append(
            f"History: {entry.get('at')} {entry.get('field')} {entry.get('from')} -> {entry.get('to')}{reason}"
        )
    return "\n".join(lines)


def technical_details(
    session: str | os.PathLike[str] | None = None, *, error: str | None = None, include_log: bool = True
) -> str:
    """Everything a person would need to paste when reporting a problem."""
    parts = [describe_versions()]
    if error:
        parts.append("Problem\n-------\n" + error.strip())
    if session is not None:
        parts.append("Session\n-------\n" + session_summary(session))
        capture_log = _last_lines(Path(session) / "capture.log", LOG_TAIL_LINES)
        if capture_log:
            parts.append(f"Last {len(capture_log)} lines of capture.log\n" + "\n".join(capture_log))
    if include_log:
        lines = _last_lines(log_file(), LOG_TAIL_LINES)
        if lines:
            parts.append(f"Last {len(lines)} lines of the application log\n" + "\n".join(lines))
    return "\n\n".join(parts) + "\n"


def _session_listing(folder: Path) -> list[dict[str, Any]]:
    try:
        return [
            {"name": str(path.relative_to(folder)), "bytes": path.stat().st_size}
            for path in sorted(folder.rglob("*"))
            if path.is_file()
        ]
    except OSError:
        return []


def export_diagnostic_report(
    destination: str | os.PathLike[str], sessions: Iterable[str | os.PathLike[str]] = (), *, note: str = ""
) -> Path:
    """Write the diagnostic zip to ``destination`` and return its path.

    An existing file is never overwritten: a number is added to the name instead.
    """
    destination = Path(destination)
    target, number = destination, 2
    while target.exists():
        target = destination.with_name(f"{destination.stem} ({number}){destination.suffix}")
        number += 1
    partial = target.with_name(target.name + ".part")
    versions = collect_versions()
    with zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED) as archive:
        created = datetime.now().astimezone().isoformat(timespec="seconds")
        archive.writestr(
            "README.txt", f"Capture diagnostic report, created {created}\n{note}\n\n{describe_versions(versions)}\n"
        )
        archive.writestr("versions.json", json.dumps(versions, indent=2) + "\n")
        for folder, prefix in ((log_dir(), "logs"), (crash_dir(), "crashes")):
            if folder.is_dir():
                for path in sorted(folder.iterdir()):
                    if path.is_file():
                        try:
                            archive.writestr(f"{prefix}/{path.name}", _tail(path))
                        except OSError as error:
                            archive.writestr(f"{prefix}/{path.name}.unreadable.txt", str(error))
        used: set[str] = set()
        for session in sessions:
            folder = Path(session)
            name, suffix = folder.name or "session", 2
            while name in used:
                name, suffix = f"{folder.name}-{suffix}", suffix + 1
            used.add(name)
            base = f"sessions/{name}"
            archive.writestr(f"{base}/summary.txt", session_summary(folder) + "\n")
            archive.writestr(f"{base}/files.json", json.dumps(_session_listing(folder), indent=2) + "\n")
            wanted = [folder / file_name for file_name in SESSION_FILES]
            for pattern in SESSION_PATTERNS:
                wanted += sorted(folder.glob(pattern))
            for path in wanted:
                if path.is_file():
                    try:
                        archive.writestr(f"{base}/{path.name}", _tail(path))
                    except OSError as error:
                        archive.writestr(f"{base}/{path.name}.unreadable.txt", str(error))
    os.replace(partial, target)
    return target
