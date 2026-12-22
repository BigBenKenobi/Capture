"""Field-order calibration: measure it, show it, decide it, and never guess silently.

An interlaced frame holds two fields captured 1/50 s apart (PAL). If playback shows them in
the wrong order, motion judders back and forth. The container's field-order flag is only a
claim made by the driver; the picture itself is the evidence.

How the measurement works
-------------------------
For each pair of consecutive frames n and n+1 the analysis compares:

- the bottom field of n with the top field of n+1: neighbours in time if the recording is
  top field first (TFF);
- the top field of n with the bottom field of n+1: neighbours in time if it is bottom field
  first (BFF).

Whichever pair is the true neighbour is one field period apart; the other is three apart, so
under motion the true neighbours differ much less. Each frame pair with clear motion votes.
Still pictures, and progressive material where both fields show the same instant, cast no
votes, and with too few votes the result stays ``unknown``.
"""

from __future__ import annotations

import datetime
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from typing import Any

import numpy as np

from . import media

ORDERS = ("tff", "bff")
UNKNOWN = "unknown"

MINIMUM_VOTES = 25  # Frame pairs with clear motion needed before deciding anything.
DECISIVE_SHARE = 0.90  # Share of votes the winner needs.
VOTE_MARGIN = 0.12  # Relative difference between the two hypotheses needed to vote.
MOTION_FLOOR = 0.6  # Smallest mean luma difference (0-255) treated as more than rounding.


def split_fields(frame: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Top field (lines 0, 2, 4…) and bottom field (lines 1, 3, 5…)."""
    height = frame.shape[0] - frame.shape[0] % 2
    return frame[0:height:2], frame[1:height:2]


def field_image(frame: np.ndarray, which: str) -> np.ndarray:
    """One field shown at full frame height by repeating its lines, for field stepping."""
    top, bottom = split_fields(frame)
    return np.repeat(top if which == "top" else bottom, 2, axis=0)


def field_sequence(frames: Iterable[np.ndarray], order: str) -> Iterable[tuple[int, str, np.ndarray]]:
    """Fields in the temporal order implied by ``order``: ``(frame index, 'top'|'bottom', image)``."""
    if order not in ORDERS:
        raise ValueError("order must be tff or bff")
    sequence = ("top", "bottom") if order == "tff" else ("bottom", "top")
    for index, frame in enumerate(frames):
        for which in sequence:
            yield index, which, field_image(frame, which)


def _field_distance(top: np.ndarray, bottom: np.ndarray) -> float:
    """Mean absolute difference between a top and a bottom field, each interpolated onto the
    other's line positions so the half-line vertical offset between fields cancels."""
    top = top.astype(np.int16)
    bottom = bottom.astype(np.int16)
    top_at_bottom = (top[:-1] + top[1:]) // 2  # Lines 1, 3, 5… estimated from the top field.
    bottom_at_top = (bottom[:-1] + bottom[1:]) // 2  # Lines 2, 4, 6… estimated from the bottom field.
    return float(np.abs(top_at_bottom - bottom[:-1]).mean() + np.abs(bottom_at_top - top[1:]).mean()) / 2


@dataclass
class FieldOrderAnalysis:
    order: str = UNKNOWN  # "tff", "bff" or "unknown".
    confidence: float = 0.0  # 0..1; 0 whenever order is unknown.
    confidence_label: str = "none"  # "high", "medium", "low" or "none".
    reason: str = "No frames were analysed."
    tff_votes: int = 0
    bff_votes: int = 0
    undecided_pairs: int = 0  # Motion present but neither order clearly better.
    still_pairs: int = 0  # No motion to judge.
    pairs: int = 0
    interlaced_motion_share: float = 0.0  # Share of moving pairs showing separate field instants.
    container_tag: str = "unknown"
    windows: list[dict[str, Any]] = field(default_factory=list)
    analysed_at: str = ""

    @property
    def conclusive(self) -> bool:
        return self.order in ORDERS

    def to_dict(self) -> dict[str, Any]:
        return {"schema": "capture.field-order-analysis", "schema_version": 1, **asdict(self)}


class FieldOrderMeter:
    """Feed frames in order; read the verdict at any time. Cuts between windows call ``cut()``."""

    def __init__(self) -> None:
        self.tff = self.bff = self.undecided = self.still = self.pairs = 0
        self._previous: tuple[np.ndarray, np.ndarray] | None = None

    def cut(self) -> None:
        self._previous = None

    def feed(self, frame: np.ndarray) -> None:
        fields = split_fields(frame)
        if self._previous is not None:
            self._judge(self._previous, fields)
        self._previous = fields

    def _judge(self, earlier, later) -> None:
        top_a, bottom_a = earlier
        top_b, bottom_b = later
        as_tff = _field_distance(top_b, bottom_a)  # Small if bottom(n) → top(n+1) are neighbours.
        as_bff = _field_distance(top_a, bottom_b)  # Small if top(n) → bottom(n+1) are neighbours.
        self.pairs += 1
        margin = (as_bff - as_tff) / (as_bff + as_tff + 1e-6)
        if abs(as_bff - as_tff) >= MOTION_FLOOR and margin > VOTE_MARGIN:
            self.tff += 1
        elif abs(as_bff - as_tff) >= MOTION_FLOOR and margin < -VOTE_MARGIN:
            self.bff += 1
        else:
            # No verdict from this pair. Tell a still picture from one that moves without
            # field evidence: the two fields of one frame differ only by noise and vertical
            # detail, so a frame-to-frame change clearly above that is real motion.
            within = _field_distance(top_b, bottom_b)
            frame_motion = float(np.abs(top_b.astype(np.int16) - top_a.astype(np.int16)).mean())
            if frame_motion < 1.3 * within + MOTION_FLOOR:
                self.still += 1
            else:
                self.undecided += 1

    def counts(self) -> dict[str, int]:
        return {
            "tff_votes": self.tff,
            "bff_votes": self.bff,
            "undecided_pairs": self.undecided,
            "still_pairs": self.still,
            "pairs": self.pairs,
        }

    def result(self) -> FieldOrderAnalysis:
        votes = self.tff + self.bff
        moving = votes + self.undecided
        analysis = FieldOrderAnalysis(
            tff_votes=self.tff,
            bff_votes=self.bff,
            undecided_pairs=self.undecided,
            still_pairs=self.still,
            pairs=self.pairs,
            interlaced_motion_share=votes / moving if moving else 0.0,
            analysed_at=datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
        )
        if self.pairs == 0:
            return analysis
        if moving < MINIMUM_VOTES:
            analysis.reason = (
                f"Not enough motion to judge: only {moving} of {self.pairs} frame pairs moved "
                f"(at least {MINIMUM_VOTES} are needed). Analyse a passage with steady movement."
            )
            return analysis
        if votes < MINIMUM_VOTES or votes < 0.2 * moving:
            analysis.reason = (
                "The picture moves, but both fields of each frame show the same instant, so this "
                "passage looks progressive (for example film or a paused game) and carries no "
                "field-order evidence. Analyse camera footage with motion."
            )
            return analysis
        winner, winning = ("tff", self.tff) if self.tff >= self.bff else ("bff", self.bff)
        share = winning / votes
        if share < DECISIVE_SHARE:
            analysis.reason = (
                f"The evidence conflicts: {self.tff} frame pairs look top field first and "
                f"{self.bff} look bottom field first. The recording may mix sources or the "
                "field order may change part-way; review it by eye."
            )
            return analysis
        evidence = min(1.0, votes / (4 * MINIMUM_VOTES))  # Saturates at 100 votes.
        coverage = min(1.0, votes / max(1, moving) / 0.6)  # Most moving pairs should vote.
        analysis.order = winner
        analysis.confidence = round(share * (0.6 + 0.25 * evidence + 0.15 * coverage), 3)
        analysis.confidence_label = (
            "high" if analysis.confidence >= 0.9 else "medium" if analysis.confidence >= 0.75 else "low"
        )
        name = "top field first (TFF)" if winner == "tff" else "bottom field first (BFF)"
        analysis.reason = (
            f"{winning} of {votes} moving frame pairs ({share:.0%}) are consistent with {name}; "
            f"{self.still} pairs were still and {self.undecided} were unclear."
        )
        return analysis


def analyse_frames(frames: Iterable[np.ndarray]) -> FieldOrderAnalysis:
    meter = FieldOrderMeter()
    for frame in frames:
        meter.feed(frame)
    return meter.result()


def analyse_file(
    path, windows: int = 5, window_seconds: float = 20.0, analysis_width: int = 180, progress=None
) -> FieldOrderAnalysis:
    """Measure field order from windows spread across a recording. The file is only read."""
    info = media.probe(path)
    if info.height % 2:
        raise media.MediaError("Field order needs an even number of scan lines.")
    meter = FieldOrderMeter()
    spans = media.spread_windows(info, windows, window_seconds)
    details = []
    for number, span in enumerate(spans):
        before = meter.counts()
        meter.cut()
        for frame in media.read_frames(info, span, width=min(analysis_width, info.width)):
            meter.feed(frame)
        after = meter.counts()
        details.append(
            {
                "start_seconds": round(span.start, 3),
                "seconds": round(span.length, 3),
                **{key: after[key] - before[key] for key in after},
            }
        )
        if progress:
            progress(number + 1, len(spans))
    analysis = meter.result()
    analysis.container_tag = info.field_order_tag
    analysis.windows = details
    return analysis


# Decisions ----------------------------------------------------------------------------------


@dataclass
class FieldOrderDecision:
    """The field order to use for one recording, and where that answer came from.

    Sources in order of authority:

    1. ``tape_override``: the person chose it for this tape.
    2. ``recording_analysis``: measured conclusively from this recording.
    3. ``device_profile``: the validated order for this capture device, used *because* this
       recording gave no verdict. The decision then says so and asks for review.
    4. ``none``: nothing is known; ``order`` is ``unknown``.

    The previous tape's result is never a source.
    """

    order: str
    source: str
    confidence: float | None
    needs_review: bool
    explanation: str
    recording_evidence: str  # This recording's own measurement: "tff", "bff" or "unknown".

    def to_dict(self) -> dict[str, Any]:
        return {"schema": "capture.field-order-decision", "schema_version": 1, **asdict(self)}


def decide(
    analysis: FieldOrderAnalysis | None = None,
    tape_override: str | None = None,
    device_order: str | None = None,
    device_confidence: float | None = None,
) -> FieldOrderDecision:
    for label, value in (("tape_override", tape_override), ("device_order", device_order)):
        if value not in (None, UNKNOWN, *ORDERS):
            raise ValueError(f"{label} must be tff, bff, unknown or None")
    measured = analysis.order if analysis is not None and analysis.conclusive else UNKNOWN
    device = device_order if device_order in ORDERS else None
    if tape_override in ORDERS:
        disagreement = measured in ORDERS and measured != tape_override
        return FieldOrderDecision(
            tape_override,
            "tape_override",
            None,
            disagreement,
            f"Set by hand for this tape to {tape_override.upper()}."
            + (
                f" The automatic analysis measured {measured.upper()}; check the side-by-side preview."
                if disagreement
                else ""
            ),
            measured,
        )
    if measured in ORDERS:
        conflict = device is not None and device != measured
        weak = analysis.confidence_label == "low"
        return FieldOrderDecision(
            measured,
            "recording_analysis",
            analysis.confidence,
            conflict or weak,
            f"Measured from this recording: {analysis.reason}"
            + (
                f" This differs from the capture device's calibrated {device.upper()}; "
                "confirm with the side-by-side preview."
                if conflict
                else ""
            )
            + (" Confidence is low; confirm with the side-by-side preview." if weak and not conflict else ""),
            measured,
        )
    why = analysis.reason if analysis is not None else "This recording has not been analysed."
    if device is not None:
        return FieldOrderDecision(
            device,
            "device_profile",
            device_confidence,
            True,
            f"This recording gave no verdict ({why}) The capture device's calibrated field order "
            f"{device.upper()} is used as a stand-in until this tape is confirmed.",
            UNKNOWN,
        )
    return FieldOrderDecision(
        UNKNOWN, "none", None, True, f"Field order is unknown. {why} Choose it with the side-by-side preview.", UNKNOWN
    )


# Preview ------------------------------------------------------------------------------------


PREVIEW_METHODS = {
    # Each output picture is built from one field only, so nothing from the neighbouring
    # field can soften the judder of a wrong field order.
    "estdif": "estdif=mode=field:parity={order}:deint=all",
    # Motion-adaptive: nicer on still detail, but it may weave low-contrast motion and hide judder.
    "yadif": "yadif=mode=send_field:parity={order}:deint=all",
}


def comparison_filter(slow_motion: float = 1.0, panel_width: int | None = None, method: str = "estdif") -> str:
    """Filter graph showing the same footage deinterlaced as TFF (left) and BFF (right).

    Each field becomes its own picture, so the preview runs at full temporal resolution
    (50 pictures a second for PAL). The correct side moves smoothly; the wrong side judders.
    ``slow_motion`` 4.0 plays four times slower. Video only: slowed audio is not meaningful.
    """
    if slow_motion <= 0:
        raise ValueError("slow_motion must be positive")
    if method not in PREVIEW_METHODS:
        raise ValueError(f"method must be one of {', '.join(PREVIEW_METHODS)}")
    scale = f",scale={panel_width}:-2" if panel_width else ""
    slow = f",setpts={slow_motion:g}*PTS" if slow_motion != 1.0 else ""
    left, right = (PREVIEW_METHODS[method].format(order=order) for order in ORDERS)
    return (
        "split[capture_l][capture_r];"
        f"[capture_l]{left}{scale}[capture_tff];"
        f"[capture_r]{right}{scale}[capture_bff];"
        f"[capture_tff][capture_bff]hstack=inputs=2{slow}"
    )


def comparison_command(
    path,
    start: float = 0.0,
    seconds: float | None = 10.0,
    slow_motion: float = 1.0,
    panel_width: int | None = None,
    size: tuple[int, int] | None = None,
    method: str = "estdif",
) -> list[str]:
    """FFmpeg command that writes the side-by-side comparison to stdout as raw RGB frames.

    The master is an input only. ``size`` (width, height) of the output is
    ``(2 * panel width, panel height)``; pass it when the reader needs fixed dimensions.
    """
    graph = comparison_filter(slow_motion, panel_width, method)
    if size:
        graph += f",scale={size[0]}:{size[1]}"
    command = [media.FFMPEG, "-v", "error", "-nostdin"]
    if start > 0:
        command += ["-ss", f"{start:.6f}"]
    if seconds is not None:
        command += ["-t", f"{seconds:.6f}"]
    return command + [
        "-i",
        str(path),
        "-map",
        "0:v:0",
        "-vf",
        graph + ",format=rgb24",
        "-fps_mode",
        "passthrough",
        "-f",
        "rawvideo",
        "pipe:1",
    ]


def review_clip_command(
    path, output, order: str, start: float = 0.0, seconds: float = 5.0, slow_motion: float = 1.0
) -> list[str]:
    """Command for a lossless full-temporal-resolution review clip in one field order.

    ``-n`` makes FFmpeg refuse to replace an existing file.
    """
    if order not in ORDERS:
        raise ValueError("order must be tff or bff")
    video = PREVIEW_METHODS["estdif"].format(order=order)
    command = [
        media.FFMPEG,
        "-v",
        "error",
        "-nostdin",
        "-n",
        "-ss",
        f"{start:.6f}",
        "-t",
        f"{seconds:.6f}",
        "-i",
        str(path),
        "-map",
        "0:v:0",
    ]
    if slow_motion != 1.0:
        video += f",setpts={slow_motion:g}*PTS"
    else:
        command += ["-map", "0:a:0?", "-c:a", "pcm_s16le"]
    return command + ["-vf", video, "-c:v", "ffv1", "-level", "3", str(output)]
