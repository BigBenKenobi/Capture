"""Tell a capture device that went away apart from a fault in the recording.

When the capture device is unplugged (or stops responding) in the middle of a recording,
FFmpeg loses its inputs, finishes the master by itself and exits. The recorder did not ask
for that, so its report says "Capture exited unexpectedly"; the sound card's last gasp is
logged as an xrun, which the engine's check reports as "input/timestamp errors"; and the
master ends a moment before the recorder noticed. Each of those is an error to the engine,
so the recording used to read as *failed its checks*, although the master holds, intact,
everything the device delivered before it went.

How the recording ended and whether the saved file is sound are separate answers (the
recording state and the integrity state). This module re-reads the evidence after the
engine's check and takes those errors out of the integrity verdict **only when every one of
them is accounted for by the loss of the device**:

* ``capture.log`` shows the device going away (the kernel's "No such device" or
  "Input/output error" on a capture input);
* the master was decoded in full and matches the input audit (the engine's own result is
  present; a decode, checksum or comparison failure is its own error and is never set aside);
* every error is one of the kinds a vanishing device causes: the unexpected exit, the master
  no longer growing, the cut-off preview picture, the master ending before the stop, and
  input warnings in the log;
* every input warning in the log comes at or after the line where the device went. A warning
  from earlier in the recording is a fault of its own;
* a gap in the timestamps is accepted only in the last moments before the end, and only if
  what is left of the clock error without those gaps is within the engine's own allowance.

If any one of these does not hold, the report is left exactly as the engine wrote it, with a
note saying why. When they all hold the errors move to ``report["device_loss"]``, the
integrity verdict comes from the audit alone, and ``automatic_checks`` becomes
``"incomplete"``: never a plain pass, because the recording did not run to its end. The
recording state stays "interrupted".
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from fractions import Fraction
from pathlib import Path
from typing import Any

from ..reliability.device import is_disconnection_line

log = logging.getLogger("capture.verification")

EXIT_ERROR = "Capture exited unexpectedly with status"
STOPPED_ERROR = "Master packets stopped advancing on disk."
PREVIEW_ERROR = "Preview ended with an incomplete RGB frame."
END_LAG_ERROR = re.compile(r"^Captured (video|audio) ended [\d.]+s before the stop request")
LOG_ERROR = "Capture reported input/timestamp errors"
DISCONTINUITY_ERROR = "Captured input has timestamp discontinuities"
CLOCK_SPAN_ERROR = "Audio/video clock span errors differ by more than"
# The engine's own rule for a log line that counts as an input warning (validate_session).
LOG_WARNING = re.compile(r"\bxrun\b|\boverrun\b|\bcorrupt\b|non.?monoton", re.I)
# A timestamp gap this close to the end of its track belongs to the device going away.
TAIL_SECONDS = 2.0
SUMMARY = "The capture device was lost during the recording. Everything it delivered before then is saved and intact."


def _decline(report: dict[str, Any], why: str) -> dict[str, Any]:
    report["device_loss"] = {"schema_version": 1, "explained": False, "why_not": why}
    log.info("Errors were not attributed to the loss of the capture device: %s", why)
    return report


def track_gaps(source: Path, hashes, stream: int) -> tuple[list[dict[str, float]], float]:
    """Every timestamp gap of one track of the input audit, and where the track ends.

    The rule is the engine's (``compare_audit``): a video frame that does not follow the last
    one by a frame period, give or take half a frame; a block of sound that does not follow
    the last one by its own length, give or take 5 ms.
    """
    gaps: list[dict[str, float]] = []
    last = None
    end = Fraction(0)
    for record in hashes(source, stream):
        pts, size = record[0], record[3]
        if last is not None:
            expected = Fraction(1, 25) if stream == 0 else Fraction(last[1], 48000 * 4)
            tolerance = Fraction(1, 50) if stream == 0 else Fraction(1, 200)
            gap = pts - last[0] - expected
            if pts <= last[0] or abs(gap) > tolerance:
                gaps.append({"at_seconds": float(pts), "gap_seconds": float(gap)})
        last = (pts, size)
        end = pts + record[2]
    return gaps, float(end)


def _early_warnings(lines: Iterable[str]) -> tuple[list[str], list[str]]:
    """Input warnings logged before the device went, and the lines that show it going."""
    early: list[str] = []
    gone: list[str] = []
    for line in lines:
        if is_disconnection_line(line):
            gone.append(line.strip())
        elif not gone and not line.startswith("[null @") and LOG_WARNING.search(line):
            early.append(line.strip())
    return early, gone


def _tail_gaps(folder: Path, master: dict[str, Any], hashes) -> tuple[dict[str, list[dict[str, float]]], str]:
    """The gaps of both tracks, or the reason they are not all at the very end."""
    found: dict[str, list[dict[str, float]]] = {}
    for stream, track in enumerate(("video", "audio")):
        expected = master[track].get("discontinuities") or 0
        if not expected:
            found[track] = []
            continue
        try:
            gaps, end = track_gaps(folder / "source.framehash", hashes, stream)
        except (OSError, RuntimeError, ValueError) as error:
            return {}, f"the input audit could not be re-read: {error}"
        if len(gaps) != expected:
            return {}, "the gaps found do not match the check's own count"
        for gap in gaps:
            if gap["at_seconds"] < end - TAIL_SECONDS:
                return {}, (
                    f"a gap in the {track} at {gap['at_seconds']:.1f} s is not at the end of the recording, "
                    "where the device was lost"
                )
        found[track] = gaps
    return found, ""


def explain_device_loss(folder: str | Path, report: dict[str, Any], hashes) -> dict[str, Any]:
    """Take the errors caused by a lost capture device out of the integrity verdict.

    ``hashes`` is the engine's framehash reader (``hardware_capture.hashes``). The report is
    changed in place and returned. It is untouched when the device was not lost, and gains
    only a ``device_loss`` note saying why not when anything is left unexplained.
    """
    folder = Path(folder)
    errors = report.get("errors")
    if not isinstance(errors, list) or not errors:
        return report
    try:
        lines = (folder / "capture.log").read_text(errors="replace").splitlines()
    except OSError:
        return report
    early, gone = _early_warnings(lines)
    if not gone:
        return report  # The device was not lost: nothing here is ours to explain.
    master = report.get("master")
    if not isinstance(master, dict) or not all(isinstance(master.get(track), dict) for track in ("video", "audio")):
        return _decline(report, "the master could not be decoded and compared with what the device delivered")
    set_aside: list[str] = []
    timing: list[str] = []
    for error in map(str, errors):
        if error.startswith((DISCONTINUITY_ERROR, CLOCK_SPAN_ERROR)):
            timing.append(error)
        elif error.startswith((EXIT_ERROR, STOPPED_ERROR, PREVIEW_ERROR, LOG_ERROR)) or END_LAG_ERROR.match(error):
            set_aside.append(error)
        else:
            return _decline(report, f"the check found an error that a lost device does not explain: {error}")
    if early and any(error.startswith(LOG_ERROR) for error in set_aside):
        return _decline(report, f"the log has an input warning from before the device was lost: {early[0]}")
    gaps: dict[str, list[dict[str, float]]] = {"video": [], "audio": []}
    leftover = 0.0
    if timing:
        gaps, why = _tail_gaps(folder, master, hashes)
        if why:
            return _decline(report, why)
        if not gaps["video"] and not gaps["audio"]:
            return _decline(report, "the timing is off without any gap at the end of the recording")
        # relative = audio span error - video span error, and each gap lengthens its own track's span.
        net = sum(gap["gap_seconds"] for gap in gaps["audio"]) - sum(gap["gap_seconds"] for gap in gaps["video"])
        relative = float(master.get("relative_clock_span_error_seconds") or 0.0)
        allowed = float(master.get("relative_clock_span_allowed_seconds") or 0.1)
        leftover = abs(relative - net)
        if leftover > allowed:
            return _decline(report, f"{leftover * 1000:.0f} ms of clock error remains after the final gaps")
    report["errors"] = []
    report["device_loss"] = {
        "schema_version": 1,
        "explained": True,
        "summary": SUMMARY,
        "set_aside_errors": set_aside + timing,
        "log_lines": gone[:5],
        "gaps_at_end": gaps,
        "clock_error_left_over_seconds": round(leftover, 4),
        "tail_seconds": TAIL_SECONDS,
    }
    if report.get("automatic_checks") == "fail":
        report["automatic_checks"] = "incomplete"  # Never a pass: the recording did not run to its end.
    log.warning(
        "Check: the capture device was lost; the saved master is intact (%d error(s) set aside)",
        len(set_aside) + len(timing),
    )
    return report
