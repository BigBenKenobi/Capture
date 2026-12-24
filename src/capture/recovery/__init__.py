"""Find and salvage interrupted recordings without touching the original master."""

from .marker import MARKER_NAME, RecordingMarker, marker_status
from .matroska import container_state
from .salvage import RecoveryRefused, recover_session
from .scan import (
    Finding,
    inspect_session,
    interrupted_sessions,
    recovered_copy,
    recovery_attempts,
    scan_library,
)

__all__ = [
    "MARKER_NAME",
    "RecordingMarker",
    "marker_status",
    "container_state",
    "RecoveryRefused",
    "recover_session",
    "Finding",
    "inspect_session",
    "interrupted_sessions",
    "recovered_copy",
    "recovery_attempts",
    "scan_library",
]
