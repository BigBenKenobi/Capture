"""Find interrupted recordings in a library folder. Read-only: nothing is changed.

Works on sessions written by the existing recorder (no marker file) and on
sessions that carry a recording marker. Damaged or missing metadata is reported
as a problem on that session; it never stops the scan.
"""

import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..reliability._io import read_json
from .marker import marker_status
from .matroska import container_state

MASTER = "master.mkv"
RECOVERY_DIR = "recovery"
HISTORY = Path("reports") / "recovery-history.json"
# A master written to this recently, with no report and no marker, may still be recording.
ACTIVE_GRACE_SECONDS = 15.0


@dataclass
class Finding:
    path: str
    status: str  # active | interrupted | verification_pending | complete | unreadable
    recording_state: str  # recording | complete | stopped_early | interrupted | recovered | unknown
    needs_recovery: bool = False
    # The master is whole but was never checked: the check never ran or never finished, or the
    # recorder was killed before it could save its report (FFmpeg finished the file by itself).
    needs_check: bool = False
    recovered: bool = False
    recovery_attempts: int = 0
    master: dict = field(default_factory=dict)
    metadata: dict = field(default_factory=dict)  # file name -> ok | missing | damaged…
    problems: list = field(default_factory=list)

    def as_dict(self):
        return asdict(self)


def evidence_path(session, name):
    """Evidence files live in the session folder today and in ``evidence/`` in the planned layout."""
    session = Path(session)
    nested = session / "evidence" / name
    return nested if nested.exists() else session / name


def recovery_attempts(session):
    value, problem = read_json(Path(session) / HISTORY)
    if problem or not isinstance(value, dict) or not isinstance(value.get("attempts"), list):
        return []
    return [attempt for attempt in value["attempts"] if isinstance(attempt, dict)]


def recovered_copy(session):
    """The newest recovered copy of an interrupted master that is still on disk, or ``None``.

    The copy holds the same picture and sound packets as the unfinished master, in a file
    that players and tools can open and seek in.
    """
    session = Path(session)
    for attempt in reversed(recovery_attempts(session)):
        name = attempt.get("recovered_file")
        if attempt.get("outcome") == "recovered" and isinstance(name, str):
            path = session / name
            if path.is_file() and path.stat().st_size > 0:
                return path
    return None


def inspect_session(path, now=None):
    path = Path(path)
    now = time.time() if now is None else now
    master = container_state(path / MASTER)
    metadata, values = {}, {}
    for name in ("session.json", "report.json", "tape.json"):
        value, problem = read_json(path / name)
        if not problem and not isinstance(value, dict):
            value, problem = None, "damaged: not a JSON object"
        metadata[name] = problem.split(":")[0] if problem else "ok"
        values[name] = value
    for name in ("source.framehash", "packets.jsonl", "capture.log"):
        metadata[name] = "ok" if evidence_path(path, name).exists() else "missing"
    problems = [
        f"{name} is {state}"
        for name, state in metadata.items()
        if state != "ok" and (name != "tape.json" or state != "missing")
    ]
    report = values["report.json"]
    marker, _ = marker_status(path)
    attempts = recovery_attempts(path)
    recovered = any(attempt.get("outcome") == "recovered" for attempt in attempts)
    finding = Finding(
        str(path),
        "complete",
        "complete",
        master=master,
        metadata=metadata,
        problems=problems,
        recovered=recovered,
        recovery_attempts=len(attempts),
    )

    if marker == "live":
        finding.status, finding.recording_state = "active", "recording"
        return finding
    try:
        age = now - (path / MASTER).stat().st_mtime
    except OSError:
        age = None
    if (
        marker == "absent"
        and report is None
        and metadata["report.json"] == "missing"
        and age is not None
        and age < ACTIVE_GRACE_SECONDS
    ):
        finding.status, finding.recording_state = "active", "recording"
        problems.append("master was written to moments ago; it may still be recording")
        return finding

    if master["state"] != "finalized":
        problems.append(
            {
                "missing": "there is no master file",
                "empty": "the master file is empty",
                "unfinalized": "the master was never finalised (the recorder stopped mid-write)",
                "truncated": "the master is shorter than its own header says",
                "not_matroska": "the master is not a readable Matroska file",
            }[master["state"]]
        )
    interrupted = master["state"] != "finalized" or marker in ("stale", "damaged")
    if marker == "stale":
        problems.append("the recorder process ended without closing the session")
    if report is None:
        interrupted = True
        if metadata["report.json"] == "missing":
            problems.append("the recorder never saved its report")
    else:
        stop = report.get("stop") if isinstance(report.get("stop"), dict) else {}
        if report.get("clean_exit") is False or stop.get("killed") or stop.get("terminated"):
            interrupted = True
            problems.append("FFmpeg did not shut down cleanly")
    if interrupted:
        finding.status = "interrupted"
        finding.recording_state = "recovered" if recovered else "interrupted"
        finding.needs_recovery = master["state"] in ("unfinalized", "truncated") and not recovered
    elif "automatic_checks" not in report:
        finding.status = "verification_pending"
        problems.append("the recording finished but its check never completed")
    unreported = report is None and metadata["report.json"] == "missing" and metadata["session.json"] == "ok"
    finding.needs_check = master["state"] == "finalized" and (
        unreported or (report is not None and "automatic_checks" not in report)
    )
    if not interrupted and report.get("duration_completed") is False:
        finding.recording_state = "stopped_early"
    return finding


def scan_library(root, now=None):
    """Inspect every session folder directly under ``root``. Never raises for one bad folder."""
    findings = []
    try:
        folders = sorted(entry for entry in Path(root).iterdir() if entry.is_dir())
    except OSError:
        return findings
    for folder in folders:
        try:
            if not ((folder / MASTER).exists() or (folder / "session.json").exists()):
                continue
            findings.append(inspect_session(folder, now))
        except OSError as error:
            findings.append(Finding(str(folder), "unreadable", "unknown", problems=[str(error)]))
    return findings


def interrupted_sessions(root, now=None):
    return [finding for finding in scan_library(root, now) if finding.status == "interrupted"]
