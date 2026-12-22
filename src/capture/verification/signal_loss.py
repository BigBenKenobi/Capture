"""Tell a lost input signal apart from a fault in the recording.

When the picture signal drops out (a lead is pulled, the tape has a dropout, the player
loses tracking) the capture device stops delivering frames for a moment. The master then
holds exactly what arrived, with a small gap in its video timestamps at each loss and each
return of the signal. The engine's check rightly reports those gaps, and its two timing
errors fail the recording.

That verdict is too blunt for a tape: nothing was lost that the device delivered, and the
operator needs to know *where the signal went*, not that the file is bad. This module
re-reads the evidence after the engine's check and moves those two errors into a separate,
visible outcome **only when every part of them is accounted for**:

* the only errors are the two video-timing ones (anything else stays a failure);
* the sound has no gaps at all;
* every video gap lies inside, or within a few seconds of, a picture-loss event that the
  recording guard noted while recording (``evidence/signal-events.json``);
* the video clock error left over once those gaps are added up is within the engine's own
  allowance.

If any one of these does not hold the report is left exactly as the engine wrote it. The
result is never a plain pass: ``automatic_checks`` becomes ``"signal_loss"`` and the
session's signal quality becomes "severe problems", with the times listed.
"""

from __future__ import annotations

import logging
from fractions import Fraction
from pathlib import Path
from typing import Any

from ..metadata.atomic import read_json_checked

log = logging.getLogger("capture.verification")

VERDICT = "signal_loss"  # report["automatic_checks"] when the only shortfall is an explained signal loss
DISCONTINUITY_ERROR = "Captured input has timestamp discontinuities"
CLOCK_SPAN_ERROR = "Audio/video clock span errors differ by more than"
# Event kinds that mean "no usable picture was arriving".
LOSS_KINDS = ("blue_screen", "blank_video", "signal_loss", "missing_frames", "write_stall")
# A gap may sit this far outside the noted event: the frames are lost as sync goes, a moment
# before the device's no-signal picture reaches the preview, and again as the picture comes
# back, just after the event ends. On the USB-Live2 (2026-12-22) the gaps were up to 0.6 s
# before an event's start and 0.15 s after its end.
MARGIN_SECONDS = 2.0
FRAME = Fraction(1, 25)
GAP_TOLERANCE = Fraction(1, 50)  # the engine's own tolerance for one video frame


def video_gaps(source: Path, hashes, windows: list[tuple[float, float]] | None = None):
    """Every video timestamp gap in the input audit, and the timing drift inside ``windows``.

    Returns ``(gaps, drift_seconds)``. Each gap has ``at_seconds`` (the frame's own timestamp,
    which is on the capture clock the signal events use) and ``gap_seconds``. The rule is the
    engine's (``compare_audit``): a frame that does not follow the previous one by one frame
    period, give or take half a frame. ``drift_seconds`` adds up the smaller deviations of the
    frames inside ``windows``: with no signal the device free-runs at a slightly different
    rate, which is part of the same loss and not a fault of the recording.
    """
    gaps: list[dict[str, float]] = []
    drift = Fraction(0)
    last = None
    for record in hashes(source, 0):
        pts = record[0]
        if last is not None:
            gap = pts - last - FRAME
            if pts <= last or abs(gap) > GAP_TOLERANCE:
                gaps.append({"at_seconds": float(pts), "gap_seconds": float(gap)})
            elif windows and any(start <= pts <= end for start, end in windows):
                drift += gap
        last = pts
    return gaps, float(drift)


def loss_intervals(events: Any, recording_seconds: float) -> list[dict[str, Any]]:
    """Picture-loss events as ``{"start", "end", "kind", "id"}``; an event still open at the stop runs to the end."""
    intervals = []
    for event in events if isinstance(events, list) else []:
        if not isinstance(event, dict) or event.get("kind") not in LOSS_KINDS:
            continue
        try:
            start = float(event["start"])
            end = recording_seconds if event.get("end") is None else float(event["end"])
        except (KeyError, TypeError, ValueError):
            continue
        intervals.append({"start": start, "end": max(start, end), "kind": event["kind"], "id": event.get("id")})
    return sorted(intervals, key=lambda item: item["start"])


def merged(intervals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Overlapping or touching losses joined, for showing to the operator."""
    result: list[dict[str, Any]] = []
    for item in intervals:
        if result and item["start"] <= result[-1]["end"] + 1.0:
            result[-1]["end"] = max(result[-1]["end"], item["end"])
        else:
            result.append({"start": item["start"], "end": item["end"]})
    return result


def _decline(report: dict[str, Any], why: str) -> dict[str, Any]:
    report["signal_loss"] = {"schema_version": 1, "explained": False, "why_not": why}
    log.info("Timing errors were not attributed to signal loss: %s", why)
    return report


def explain_signal_loss(folder: str | Path, report: dict[str, Any], hashes) -> dict[str, Any]:
    """Reclassify the report when its only errors are video gaps fully explained by noted signal losses.

    ``hashes`` is the engine's framehash reader (``hardware_capture.hashes``). The report is
    changed in place and returned; it is untouched (apart from a ``signal_loss`` note saying
    why not) whenever anything is left unexplained.
    """
    folder = Path(folder)
    errors = report.get("errors")
    if not isinstance(errors, list) or not errors:
        return report
    timing = [error for error in errors if str(error).startswith((DISCONTINUITY_ERROR, CLOCK_SPAN_ERROR))]
    if not timing:
        return report
    if len(timing) != len(errors):
        return _decline(report, "the check found other errors as well")
    master = report.get("master")
    if not isinstance(master, dict) or not isinstance(master.get("video"), dict):
        return _decline(report, "the check has no timing results for the master")
    if (master.get("audio") or {}).get("discontinuities"):
        return _decline(report, "the sound has gaps too, which a lost picture signal does not explain")
    document, problem = read_json_checked(folder / "evidence" / "signal-events.json", {})
    if problem or not isinstance(document, dict):
        return _decline(report, "no signal events were saved with this recording")
    video = master["video"]
    intervals = loss_intervals(document.get("events"), float(video.get("end_pts", 0.0)))
    windows = [(item["start"] - MARGIN_SECONDS, item["end"] + MARGIN_SECONDS) for item in intervals]
    try:
        gaps, drift = video_gaps(folder / "source.framehash", hashes, windows)
    except (OSError, RuntimeError, ValueError) as error:
        return _decline(report, f"the input audit could not be re-read: {error}")
    if not gaps or len(gaps) != video.get("discontinuities"):
        return _decline(report, "the gaps found do not match the check's own count")
    for gap in gaps:
        inside = next(
            (
                item
                for item in intervals
                if item["start"] - MARGIN_SECONDS <= gap["at_seconds"] <= item["end"] + MARGIN_SECONDS
            ),
            None,
        )
        if inside is None:
            return _decline(
                report, f"a video gap at {gap['at_seconds']:.1f} s is not near any noted loss of the picture signal"
            )
        gap["event"] = inside["id"]
        gap["event_kind"] = inside["kind"]
    # What is left of the clock error once the losses are taken out must fit the engine's own
    # allowance; otherwise something else is wrong with the timing. Taken out: the gaps
    # themselves (positive and negative) and the device's drift while it had no signal.
    allowed = float(master.get("relative_clock_span_allowed_seconds") or 0.1)
    net = sum(gap["gap_seconds"] for gap in gaps) + drift
    relative = float(master.get("relative_clock_span_error_seconds") or 0.0)
    # relative = audio span error - video span error, and the losses lengthen the video span by ``net``.
    leftover = abs(relative + net)
    if leftover > allowed:
        return _decline(report, f"{leftover * 1000:.0f} ms of clock error remains after the gaps are accounted for")
    report["errors"] = []
    report["signal_loss"] = {
        "schema_version": 1,
        "explained": True,
        "summary": "Complete, but the picture signal was lost during the recording.",
        "losses": merged([item for item in intervals if any(gap.get("event") == item["id"] for gap in gaps)]),
        "gaps": gaps,
        "video_seconds_missing": round(sum(max(0.0, gap["gap_seconds"]) for gap in gaps), 3),
        "drift_while_lost_seconds": round(drift, 4),
        "clock_error_left_over_seconds": round(leftover, 4),
        "margin_seconds": MARGIN_SECONDS,
        "set_aside_errors": timing,
        "audio_discontinuities": 0,
    }
    if report.get("automatic_checks") == "fail":
        complete = report.get("clean_exit") and report.get("duration_completed") and "interrupted_stall" not in report
        report["automatic_checks"] = VERDICT if complete else "incomplete"
    log.warning("Check: complete, but the signal was lost %d time(s); %d video gap(s) explained", len(
        report["signal_loss"]["losses"]), len(gaps))  # fmt: skip
    return report
