"""Run a finished recording's post-capture check on its own, outside the recorder.

This is the same check the recorder used to run straight after stopping: the engine's
``validate_session`` (full decode with CRC checking, comparison with the input audit,
timing checks), followed by the state update, provenance and archival checksums. Running
it as a separate, restartable step lets the next tape start while the last one is still
being checked, and lets an interrupted check simply start again.

    python -m capture.verification <session folder>

Exit status 0 means the check ran to the end (its verdict is in ``report.json`` and the
session state); 1 means it could not run.
"""

from __future__ import annotations

import logging
import os
from argparse import Namespace
from pathlib import Path
from typing import Any

from ..metadata.atomic import read_json_checked
from ..metadata.session import update_state
from ..metadata.states import RecordingState
from ..recording import lifecycle, preservation
from ..recovery.marker import marker_status
from ..recovery.matroska import container_state
from .device_loss import explain_device_loss
from .signal_loss import explain_signal_loss

log = logging.getLogger("capture.verification")

# Written by the check itself; left over from a check that was interrupted, they would make
# the next run refuse to start (FFmpeg is run with -n). They are derived files, never evidence
# from the capture.
DERIVED = ("decoded.framehash", "decode.log", "master-metadata.json")


class CannotVerify(RuntimeError):
    """The session is not in a state that can be checked."""


def derived_files(folder: str | os.PathLike[str]) -> list[Path]:
    return [Path(folder) / name for name in DERIVED]


def _number(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


RECORDER_LOST = "Capture was closed or crashed while it was recording."


def report_for_lost_recorder(folder: Path) -> dict[str, Any]:
    """Stand in for the report of a recorder that was killed before it could save one.

    FFmpeg can outlive the application and finish the master by itself. Such a master is whole
    and can be checked like any other; what cannot be known is when or why the recording
    stopped, so the result is always an interrupted recording, never a complete one.
    """
    if marker_status(folder)[0] == "live":
        raise CannotVerify("This recording is still in progress.")
    state = container_state(folder / "master.mkv")["state"]
    if state != "finalized":
        raise CannotVerify(
            "The recorder's report is missing and the master file was never finished, so there is no "
            "completed recording to check. If the recording was interrupted, use recovery instead."
        )
    try:
        update_state(
            folder,
            reason="the recorder ended without saving its report",
            live=False,
            recording=RecordingState.INTERRUPTED,
        )
    except (OSError, ValueError) as error:
        log.warning("Could not mark %s as interrupted: %s", folder, error)
    return {
        "stalls": [],
        "errors": [],
        "received_preview_frames": 0,
        "reconstructed": True,  # No part of this report was written by the recorder.
        "stop": {"reason": "", "recorder_lost": True},
        "capture_seconds": 0,
        "stop_source_seconds": None,
        "clean_exit": False,
        "reliability": {"failure_causes": [{"kind": "recorder_lost", "message": RECORDER_LOST}]},
    }


def verify_session(folder: str | os.PathLike[str]) -> dict[str, Any]:
    """Check the master in ``folder`` and return the updated report.

    A session whose check already reached a verdict is returned as it is.
    """
    from ..engine import hardware_capture as hardware

    folder = Path(folder)
    session, problem = read_json_checked(folder / "session.json", {})
    if problem or not isinstance(session, dict):
        raise CannotVerify(f"The session record cannot be read: {problem or 'not a session file'}.")
    if not (folder / "report.json").exists():
        report, problem = report_for_lost_recorder(folder), None
    else:
        report, problem = read_json_checked(folder / "report.json", {})
    if problem or not isinstance(report, dict):
        raise CannotVerify(
            "The recorder's report is damaged, so there is no completed recording to check. "
            "If the recording was interrupted, use recovery instead."
        )
    if not (folder / "master.mkv").is_file():
        raise CannotVerify("There is no master file in this session.")
    origin = session.get("wallclock_origin")
    if not isinstance(origin, int | float):
        raise CannotVerify("The session record has no capture start time.")
    if "automatic_checks" in report:
        return report
    for path in derived_files(folder):  # Left by a check that never finished.
        path.unlink(missing_ok=True)
    arguments = session.get("arguments") if isinstance(session.get("arguments"), dict) else {}
    args = Namespace(
        output=folder,
        review_clips=bool(arguments.get("review_clips")) and not (folder / "review").exists(),
        duration=_number(arguments.get("duration")),
        stall_after=_number(arguments.get("stall_after")),
    )
    if not isinstance(report.get("errors"), list):
        report["errors"] = []
    warning = lifecycle.checking_started(folder)
    if warning:
        log.warning("%s", warning)
    hardware.validate_session(args, float(origin), lifecycle.stamp_report(report))
    # An unplugged capture device leaves errors about how the recording ended. When they are all
    # accounted for by the device going away, the integrity verdict rests on the audit alone and
    # the recording stays "interrupted".
    explain_device_loss(folder, report, hardware.hashes)
    # A lost input signal leaves video gaps that the engine reports as timing errors. When every
    # gap is accounted for by a noted loss it becomes its own outcome, never a plain pass.
    explain_signal_loss(folder, report, hardware.hashes)
    if report.get("device_loss") or report.get("signal_loss"):
        hardware.write_json(folder / "report.json", report)
    notes = [lifecycle.checking_finished(folder, report)]
    notes += preservation.capture_checked(folder, report, float(origin))
    notes = [note for note in notes if note]
    if notes:
        report["preservation_warnings"] = notes
        hardware.write_json(folder / "report.json", report)
    return report
