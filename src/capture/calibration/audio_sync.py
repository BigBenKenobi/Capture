"""Audio synchronisation measurement: constant offset, progressive drift, sudden jumps.

Sign convention, used everywhere in Capture
-------------------------------------------
    offset = audio cue time − video cue time

A **positive** offset means the audio is **late** (heard after it is seen); a negative offset
means the audio is early. Drift is the rate at which that offset grows: +10 ppm means the
audio falls a further 36 ms behind every hour.

The measurement needs cues that are sharp in both picture and sound: a clapperboard, a
flash-and-click test clip (``capture.calibration.synthetic``), or pairs picked by hand.

Nothing in this module changes a recording. A ``SyncCorrection`` only describes filters for
*derived* copies; the preservation master always keeps its captured timing.

Tolerances
----------
Defaults follow EBU R37 (audio no more than 40 ms early or 60 ms late at the end of the
chain). ITU-R BT.1359 puts the threshold of detectability at about 45 ms early and 125 ms
late, so the default is the stricter of the two. Formal VHS validation may tighten or relax
these; the tolerance used is stored with every measurement.
"""

from __future__ import annotations

import datetime
import math
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

import numpy as np

from . import media

CONDITIONS = ("constant", "drift", "discontinuous", "unknown")

JUMP_THRESHOLD_MS = 15.0  # A sustained step in offset at least this large is a discontinuity.
DRIFT_MEANINGFUL_MS = 10.0  # Drift smaller than this over the whole recording is reported as constant.


@dataclass(frozen=True)
class SyncTolerance:
    early_ms: float = 40.0  # Audio may lead the picture by this much.
    late_ms: float = 60.0  # Audio may trail the picture by this much.
    source: str = "EBU R37 default"

    def allows(self, offset_ms: float) -> bool:
        return -self.early_ms <= offset_ms <= self.late_ms


@dataclass(frozen=True)
class CuePair:
    video_time: float  # Seconds on the master timeline.
    audio_time: float
    source: str = "auto"  # "auto" or "manual".
    window: str = ""  # "beginning", "middle", "end" or a custom label.

    @property
    def offset_ms(self) -> float:
        """Audio cue time minus video cue time. Positive: audio late."""
        return (self.audio_time - self.video_time) * 1000.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "video_time": self.video_time,
            "audio_time": self.audio_time,
            "offset_ms": round(self.offset_ms, 3),
            "source": self.source,
            "window": self.window,
        }


@dataclass
class SyncMeasurement:
    condition: str = "unknown"  # One of CONDITIONS.
    verdict: str = "unverified"  # "verified", "correction_required" or "unverified".
    explanation: str = "No cue pairs were measured."
    pair_count: int = 0
    offset_ms: float | None = None  # Offset at the start of the recording (fit intercept).
    offset_end_ms: float | None = None  # Fitted offset at the end of the recording.
    offset_uncertainty_ms: float | None = None
    drift_ppm: float | None = None
    drift_ms_per_hour: float | None = None
    drift_over_recording_ms: float | None = None
    drift_uncertainty_ms: float | None = None  # ± on drift_over_recording_ms.
    scatter_ms: float | None = None  # Robust spread of the pairs around the fit.
    confidence: float = 0.0
    confidence_label: str = "none"  # "high", "medium", "low" or "none".
    span_seconds: float = 0.0  # First to last cue.
    covers_recording: bool = False  # Cues span at least half the recording, so drift is bounded.
    duration_seconds: float | None = None
    video_resolution_ms: float | None = None  # How finely a video cue can be placed in time.
    discontinuities: list[dict[str, float]] = field(default_factory=list)
    windows: list[dict[str, Any]] = field(default_factory=list)
    pairs: list[CuePair] = field(default_factory=list)
    unpaired_video_cues: int = 0
    unpaired_audio_cues: int = 0
    tolerance: SyncTolerance = field(default_factory=SyncTolerance)
    measured_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["pairs"] = [pair.to_dict() for pair in self.pairs]
        return {
            "schema": "capture.audio-sync-measurement",
            "schema_version": 1,
            "sign_convention": "offset_ms = audio cue time - video cue time; positive means late audio",
            **value,
        }


# Cue detection ------------------------------------------------------------------------------


def detect_video_cues(
    times: Sequence[float], levels: Sequence[float], minimum_gap: float = 0.2, minimum_rise: float = 20.0
) -> list[float]:
    """Times at which the picture brightness jumps up (a flash, a clapper lamp).

    ``levels`` is mean brightness (0-255) per picture. A recording without a clear flash
    returns no cues rather than its brightest ordinary moments.
    """
    levels = np.asarray(levels, dtype=np.float64)
    if len(levels) < 3:
        return []
    base = float(np.median(levels))
    peak = float(levels.max())
    if peak - base < minimum_rise:
        return []
    threshold = base + 0.5 * (peak - base)
    bright = levels >= threshold
    rising = np.flatnonzero(bright[1:] & ~bright[:-1]) + 1
    cues: list[float] = []
    for index in rising:
        if not cues or times[index] - cues[-1] >= minimum_gap:
            cues.append(float(times[index]))
    return cues


def detect_audio_cues(
    samples: np.ndarray, sample_rate: int, origin: float = 0.0, minimum_gap: float = 0.2
) -> list[float]:
    """Times at which a sharp sound starts (a click, a clap), to the sample.

    Sound that never rises well clear of its own background returns no cues.
    """
    if samples.ndim == 2:
        level = np.abs(samples.astype(np.int32)).max(axis=1)
    else:
        level = np.abs(samples.astype(np.int32))
    if len(level) == 0:
        return []
    peak = int(level.max())
    floor = float(np.percentile(level, 75))
    if peak < 1000 or peak < 8 * max(floor, 1.0):
        return []
    threshold = max(0.3 * peak, 8 * floor)
    loud = np.flatnonzero(level >= threshold)
    if len(loud) == 0:
        return []
    gap = int(minimum_gap * sample_rate)
    firsts = loud[np.concatenate(([True], np.diff(loud) > gap))]
    reach = int(0.005 * sample_rate)
    quiet = max(0.25 * threshold, 4 * floor)
    cues = []
    for index in firsts:
        # Walk back to where the sound first left the background, up to 5 ms earlier.
        lead = level[max(0, index - reach) : index + 1]
        onset = index - (len(lead) - 1) + int(np.argmax(lead >= quiet))
        cues.append(origin + onset / sample_rate)
    return cues


def pair_cues(
    video: Sequence[float], audio: Sequence[float], maximum_offset: float = 1.0, window: str = ""
) -> tuple[list[CuePair], int, int]:
    """Match each flash with its sound. Returns ``(pairs, unpaired video, unpaired audio)``.

    A cue only pairs with a partner closer than ``maximum_offset`` and closer than half the
    spacing between cues, so neighbouring claps cannot be confused with each other.
    """
    video, audio = sorted(video), sorted(audio)
    limit = maximum_offset
    if len(video) > 1:
        limit = min(limit, 0.45 * float(np.min(np.diff(video))))
    pairs, used = [], set()
    for cue in video:
        candidates = [
            (abs(sound - cue), position)
            for position, sound in enumerate(audio)
            if position not in used and abs(sound - cue) <= limit
        ]
        if candidates:
            _, position = min(candidates)
            used.add(position)
            pairs.append(CuePair(cue, audio[position], "auto", window))
    return pairs, len(video) - len(pairs), len(audio) - len(used)


# Fitting ------------------------------------------------------------------------------------


def _mad(values: np.ndarray) -> float:
    return float(np.median(np.abs(values - np.median(values)))) * 1.4826 if len(values) else 0.0


def _slope(times: np.ndarray, offsets: np.ndarray) -> float:
    """Theil-Sen slope: the median of pairwise slopes, unmoved by a few bad cues."""
    if len(times) < 2 or float(np.ptp(times)) <= 0:
        return 0.0
    if len(times) > 300:  # Keep the pairwise work bounded on very long measurements.
        pick = np.linspace(0, len(times) - 1, 300).astype(int)
        times, offsets = times[pick], offsets[pick]
    first, second = np.triu_indices(len(times), k=1)
    spans = times[second] - times[first]
    usable = spans > 0
    return float(np.median((offsets[second] - offsets[first])[usable] / spans[usable])) if usable.any() else 0.0


def find_discontinuities(
    times: np.ndarray, offsets: np.ndarray, threshold_ms: float = JUMP_THRESHOLD_MS, slope: float = 0.0
) -> list[dict[str, float]]:
    """Sustained steps in the offset beyond what steady drift (``slope``, ms per second) explains.

    A single stray pair is not a step, and neither is the gradual change between two
    measurement windows that are far apart.
    """
    offsets = offsets - slope * times
    jumps = []
    count = len(times)
    index = 1
    while index < count - 1:
        before = offsets[max(0, index - 3) : index + 1]
        after = offsets[index + 1 : index + 4]
        if len(before) >= 2 and len(after) >= 2:
            step = float(np.median(after) - np.median(before))
            noise = max(_mad(np.diff(offsets)), 1.0)
            if abs(step) >= max(threshold_ms, 4 * noise) and abs(offsets[index + 1] - offsets[index]) >= 0.6 * abs(
                step
            ):
                jumps.append(
                    {
                        "after_seconds": float(times[index]),
                        "before_seconds": float(times[index + 1]),
                        "jump_ms": round(step, 3),
                    }
                )
                index += 2
                continue
        index += 1
    return jumps


def measure(
    pairs: Iterable[CuePair],
    duration: float | None = None,
    tolerance: SyncTolerance | None = None,
    video_resolution_ms: float | None = None,
    unpaired_video: int = 0,
    unpaired_audio: int = 0,
) -> SyncMeasurement:
    """Turn cue pairs into offset, drift and discontinuity figures with honest confidence."""
    tolerance = tolerance or SyncTolerance()
    pairs = sorted(pairs, key=lambda pair: pair.video_time)
    result = SyncMeasurement(
        pairs=pairs,
        pair_count=len(pairs),
        duration_seconds=duration,
        tolerance=tolerance,
        video_resolution_ms=video_resolution_ms,
        unpaired_video_cues=unpaired_video,
        unpaired_audio_cues=unpaired_audio,
        measured_at=datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
    )
    labels: dict[str, list[CuePair]] = {}
    for pair in pairs:
        labels.setdefault(pair.window or "all", []).append(pair)
    result.windows = [
        {
            "window": label,
            "pairs": len(group),
            "median_offset_ms": round(float(np.median([pair.offset_ms for pair in group])), 3),
            "from_seconds": round(group[0].video_time, 3),
            "to_seconds": round(group[-1].video_time, 3),
        }
        for label, group in labels.items()
    ]
    if not pairs:
        if unpaired_video or unpaired_audio:
            result.explanation = (
                f"Found {unpaired_video} flash and {unpaired_audio} sound cues but none could be "
                "matched. Pick the cue pairs by hand."
            )
        return result

    times = np.array([pair.video_time for pair in pairs])
    offsets = np.array([pair.offset_ms for pair in pairs])
    result.span_seconds = float(np.ptp(times))
    length = duration if duration else result.span_seconds

    def longest_stretch(jumps):
        edges = [0] + [int(np.searchsorted(times, jump["before_seconds"])) for jump in jumps] + [len(times)]
        start, stop = max(zip(edges[:-1], edges[1:], strict=True), key=lambda edge: edge[1] - edge[0])
        return times[start:stop], offsets[start:stop]

    # Look for jumps against the overall trend, then again against the trend of the longest
    # unbroken stretch, which a jump cannot have distorted.
    jumps = find_discontinuities(times, offsets, slope=_slope(times, offsets))
    if jumps:
        jumps = find_discontinuities(times, offsets, slope=_slope(*longest_stretch(jumps)))
    result.discontinuities = jumps
    # With jumps, the figures below describe the longest unbroken stretch only.
    fit_times, fit_offsets = longest_stretch(jumps)

    slope = _slope(fit_times, fit_offsets)  # ms of offset per second of recording.
    intercept = float(np.median(fit_offsets - slope * fit_times))
    residuals = fit_offsets - (intercept + slope * fit_times)
    scatter = _mad(residuals)
    count = len(fit_times)
    spread = float(np.std(fit_times))
    # Uncertainties are two standard errors, never claimed finer than the data allow.
    # With only a few cues their spread says little, so fall back on how finely a cue can be placed.
    placement = 0.5 if video_resolution_ms is None else video_resolution_ms / math.sqrt(12)
    noise = max(scatter, 0.25) if count >= 4 else max(scatter, placement)
    offset_uncertainty = 2 * noise / math.sqrt(count)
    slope_error = (noise / (math.sqrt(count) * spread)) if count >= 3 and spread > 0 else None

    result.scatter_ms = round(scatter, 3)
    result.offset_ms = round(intercept, 3)
    result.offset_uncertainty_ms = round(offset_uncertainty, 3)
    if slope_error is not None:
        result.drift_ppm = round(slope * 1000.0, 3)
        result.drift_ms_per_hour = round(slope * 3600.0, 3)
        result.drift_over_recording_ms = round(slope * length, 3)
        result.drift_uncertainty_ms = round(2 * slope_error * length, 3)
        result.offset_end_ms = round(intercept + slope * length, 3)
    else:
        result.offset_end_ms = None

    drifting = slope_error is not None and abs(slope) > 3 * slope_error and abs(slope * length) >= DRIFT_MEANINGFUL_MS
    result.condition = "discontinuous" if result.discontinuities else "drift" if drifting else "constant"

    # Confidence: how well the offset is pinned down against a tolerance of tens of milliseconds,
    # reduced when fewer than three cues agree, and capped when drift cannot be judged.
    confidence = 1.0 / (1.0 + (offset_uncertainty / 25.0) ** 2)
    confidence *= min(1.0, count / 3) ** 0.5
    result.covers_recording = slope_error is not None and length > 0 and result.span_seconds >= 0.5 * length
    if not result.covers_recording:
        confidence = min(confidence, 0.7)  # Offset known where measured; drift over the recording is not.
    result.confidence = round(confidence, 3)
    result.confidence_label = "high" if confidence >= 0.85 else "medium" if confidence >= 0.6 else "low"

    result.verdict, result.explanation = _verdict(result, tolerance, length)
    return result


def _verdict(result: SyncMeasurement, tolerance: SyncTolerance, length: float) -> tuple[str, str]:
    def describe(value):
        return f"{abs(value):.0f} ms {'late' if value > 0 else 'early'}" if abs(value) >= 0.5 else "in sync"

    start = result.offset_ms
    if result.condition == "discontinuous":
        steps = ", ".join(
            f"{jump['jump_ms']:+.0f} ms near {jump['before_seconds']:.1f} s" for jump in result.discontinuities
        )
        return (
            "correction_required",
            f"The audio timing jumps during the recording ({steps}). A single offset or rate cannot "
            "correct this; inspect the capture around each jump.",
        )
    if result.pair_count < 3:
        return (
            "unverified",
            f"Only {result.pair_count} cue pair{'s' if result.pair_count != 1 else ''} measured "
            f"(audio {describe(start)}). At least three are needed, ideally at the beginning, middle and end.",
        )
    if not result.covers_recording:
        within = tolerance.allows(start)
        return (
            "unverified",
            f"Audio is {describe(start)} where measured ({'inside' if within else 'outside'} tolerance), but the "
            "cues do not span enough of the recording to rule out drift. Measure near the beginning and the end.",
        )
    end = result.offset_end_ms
    if tolerance.allows(start) and tolerance.allows(end):
        if result.confidence_label == "low":
            return (
                "unverified",
                f"Audio appears {describe(start)} at the start and {describe(end)} at the end, "
                "but the cues disagree too much to be sure. Measure again with sharper cues.",
            )
        drift = (
            f" drifting {result.drift_over_recording_ms:+.0f} ms over the recording"
            if result.condition == "drift"
            else ""
        )
        return (
            "verified",
            f"Audio is {describe(start)} at the start and {describe(end)} at the end{drift}, "
            f"inside the tolerance of {tolerance.early_ms:.0f} ms early to {tolerance.late_ms:.0f} ms late.",
        )
    if result.condition == "drift":
        return (
            "correction_required",
            f"Audio drifts from {describe(start)} to {describe(end)} ({result.drift_ppm:+.1f} ppm), outside the "
            "tolerance. Viewing copies need an offset and a rate correction.",
        )
    return (
        "correction_required",
        f"Audio is a constant {describe(start)}, outside the tolerance. Viewing copies need an offset correction.",
    )


def measure_manual(
    pairs: Iterable[tuple[float, float]],
    duration: float | None = None,
    tolerance: SyncTolerance | None = None,
    video_resolution_ms: float | None = None,
) -> SyncMeasurement:
    """Measure from hand-picked ``(video cue time, audio cue time)`` pairs."""
    return measure(
        [CuePair(float(video), float(audio), "manual") for video, audio in pairs],
        duration,
        tolerance,
        video_resolution_ms,
    )


# Files --------------------------------------------------------------------------------------


def brightness_track(info: media.MediaInfo, span: media.Window, field_order: str | None = None):
    """Mean brightness over time for one window: ``(times, levels, resolution in seconds)``.

    With a known field order each field is timed separately, halving the uncertainty.
    """
    period = float(1 / info.fps)
    times, levels = [], []
    for index, frame in enumerate(media.read_frames(info, span, width=min(32, info.width))):
        moment = span.frame_time(index)
        if field_order in ("tff", "bff") and frame.shape[0] % 2 == 0:
            top, bottom = float(frame[0::2].mean()), float(frame[1::2].mean())
            first, second = (top, bottom) if field_order == "tff" else (bottom, top)
            times += [moment, moment + period / 2]
            levels += [first, second]
        else:
            times.append(moment)
            levels.append(float(frame.mean()))
    return times, levels, period / 2 if field_order in ("tff", "bff") else period


def find_cues(
    path,
    start: float = 0.0,
    seconds: float | None = None,
    field_order: str | None = None,
    label: str = "",
    maximum_offset: float = 1.0,
):
    """Detect and pair cues in one stretch. Returns ``(pairs, video cues, audio cues, resolution)``."""
    info = media.probe(path)
    span = media.window(info, start, seconds)
    times, levels, resolution = brightness_track(info, span, field_order)
    video = detect_video_cues(times, levels)
    origin, samples = media.read_audio(info, span)
    audio = detect_audio_cues(samples, info.sample_rate, origin)
    pairs, _, _ = pair_cues(video, audio, maximum_offset, label)
    return pairs, video, audio, resolution


def measure_file(
    path,
    windows: int = 3,
    window_seconds: float = 60.0,
    field_order: str | None = None,
    tolerance: SyncTolerance | None = None,
    maximum_offset: float = 1.0,
    progress=None,
) -> SyncMeasurement:
    """Measure sync from cues near the beginning, middle and end of a recording. Read-only.

    ``windows=0`` analyses the whole recording, which also catches timing jumps between
    the sampled stretches at the cost of decoding everything.
    """
    info = media.probe(path)
    if not info.has_audio:
        raise media.MediaError(f"{info.path.name} has no audio track to synchronise.")
    spans = [media.window(info)] if windows <= 0 else media.spread_windows(info, windows, window_seconds)
    names = (
        ["whole recording"]
        if len(spans) == 1
        else ["beginning", "middle", "end"]
        if len(spans) == 3
        else [f"window {number + 1} of {len(spans)}" for number in range(len(spans))]
    )
    pairs: list[CuePair] = []
    lone_video = lone_audio = 0
    resolution = float(1 / info.fps)
    for number, (span, name) in enumerate(zip(spans, names, strict=True)):
        times, levels, resolution = brightness_track(info, span, field_order)
        video = detect_video_cues(times, levels)
        origin, samples = media.read_audio(info, span)
        audio = detect_audio_cues(samples, info.sample_rate, origin)
        found, missed_video, missed_audio = pair_cues(video, audio, maximum_offset, name)
        pairs += found
        lone_video += missed_video
        lone_audio += missed_audio
        if progress:
            progress(number + 1, len(spans))
    return measure(pairs, info.duration, tolerance, resolution * 1000.0, lone_video, lone_audio)


# Correction of derived copies ---------------------------------------------------------------


def rate_ratio(factor: float, sample_rate: int = 48000) -> tuple[int, int]:
    """Two whole sample rates ``(middle, played)`` with ``played / middle`` closest to ``factor``.

    FFmpeg's ``asetrate`` only takes whole rates, and one hertz at 48 kHz is already 21 ppm.
    Resampling to ``middle`` first and then declaring the audio to be at ``played`` gives
    speed changes accurate to a small fraction of a ppm.
    """
    middle = np.arange(sample_rate, 2 * sample_rate + 1, dtype=np.int64)
    played = np.rint(middle * factor).astype(np.int64)
    best = int(np.argmin(np.abs(played / middle - factor)))
    return int(middle[best]), int(played[best])


@dataclass(frozen=True)
class SyncCorrection:
    """Timing correction for viewing and restored copies. Never applied to a master.

    ``offset_ms`` and ``rate_ppm`` are the *measured* error in the usual sign convention
    (positive: audio late / falling behind); the filters undo it.
    """

    offset_ms: float = 0.0
    rate_ppm: float = 0.0

    @classmethod
    def from_measurement(cls, measurement: SyncMeasurement, correct_drift: bool | None = None) -> SyncCorrection:
        """Offset always; rate only when drift was actually established (or when forced)."""
        if measurement.offset_ms is None or measurement.condition in ("unknown", "discontinuous"):
            raise ValueError("This measurement does not support a simple offset and rate correction.")
        if correct_drift is None:
            correct_drift = measurement.condition == "drift"
        return cls(measurement.offset_ms, (measurement.drift_ppm or 0.0) if correct_drift else 0.0)

    @property
    def is_identity(self) -> bool:
        return abs(self.offset_ms) < 0.01 and abs(self.rate_ppm) < 0.001

    def audio_filters(self, sample_rate: int = 48000) -> list[str]:
        """FFmpeg audio filters, in order, that bring the audio back into sync.

        Late audio is advanced by trimming its start; early audio is delayed with silence.
        Drift is removed by resampling by a few parts per million, far below audible pitch change.
        """
        filters = []
        if self.offset_ms >= 0.01:
            filters += [f"atrim=start={self.offset_ms / 1000.0:.6f}", "asetpts=PTS-STARTPTS"]
        elif self.offset_ms <= -0.01:
            filters.append(f"adelay={-self.offset_ms:.3f}:all=1")
        if abs(self.rate_ppm) >= 0.001:
            middle, played = rate_ratio(1 + self.rate_ppm / 1e6, sample_rate)
            filters += [f"aresample={middle}", f"asetrate={played}", f"aresample={sample_rate}"]
        return filters

    def describe(self) -> str:
        if self.is_identity:
            return "No timing correction."
        parts = []
        if abs(self.offset_ms) >= 0.01:
            parts.append(f"audio moved {abs(self.offset_ms):.1f} ms {'earlier' if self.offset_ms > 0 else 'later'}")
        if abs(self.rate_ppm) >= 0.001:
            parts.append(f"audio rate changed by {self.rate_ppm:+.2f} ppm")
        return "Derived copy only: " + " and ".join(parts) + "."

    def to_dict(self) -> dict[str, Any]:
        return {"offset_ms": self.offset_ms, "rate_ppm": self.rate_ppm}
