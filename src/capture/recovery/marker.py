"""A marker file that says "a recorder owns this session right now".

The recorder creates it before FFmpeg starts and removes it after the report is
saved. A marker left behind by a process that no longer exists means the
recording was interrupted; a marker whose process is alive means the session is
still being recorded and must not be touched by recovery.
"""

import os
import socket
from pathlib import Path

from ..reliability._io import read_json, utc_now, write_json_atomic

MARKER_NAME = "recording.marker.json"


def _boot_id():
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return None


def _process_start(pid):
    """Kernel start tick of ``pid``; guards against a recycled process id."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return int(stat.rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, IndexError):
        return None


class RecordingMarker:
    def __init__(self, session):
        self.path = Path(session) / MARKER_NAME

    def create(self, **details):
        """Write the marker. ``details`` (app version, device ids…) are stored as given."""
        pid = os.getpid()
        write_json_atomic(
            self.path,
            {
                "schema": "capture.recording-marker",
                "schema_version": 1,
                "pid": pid,
                "process_start": _process_start(pid),
                "boot_id": _boot_id(),
                "host": socket.gethostname(),
                "started": utc_now(),
                **details,
            },
        )
        return self

    def clear(self):
        self.path.unlink(missing_ok=True)

    def __enter__(self):
        return self.create()

    def __exit__(self, *exc):
        # Cleared even after an exception: the recorder was alive to save its report.
        # Only a process that died leaves the marker behind.
        self.clear()
        return False


def marker_status(session):
    """``absent``, ``live`` (recorder still running), ``stale`` or ``damaged``."""
    value, problem = read_json(Path(session) / MARKER_NAME)
    if problem == "missing":
        return "absent", None
    if problem or not isinstance(value, dict):
        return "damaged", None
    pid = value.get("pid")
    same_boot = value.get("boot_id") is None or value.get("boot_id") == _boot_id()
    same_host = value.get("host") in (None, socket.gethostname())
    if (
        same_boot
        and same_host
        and isinstance(pid, int)
        and _process_start(pid) is not None
        and _process_start(pid) == value.get("process_start")
    ):
        return "live", value
    return "stale", value
