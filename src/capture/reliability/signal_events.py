"""Detect signal disturbances during a recording and keep them for later review.

Two kinds of evidence are kept strictly apart:

* **Proven** events come from the master file itself: packets stopped arriving
  on disk. These are capture faults.
* **Suspected** events come from looking at the preview picture and the level
  meters: a black or blue picture, a frozen picture, silence. A dark scene, a
  title card or a quiet passage looks the same, so these are warnings for a
  person to review and never count as device failures.

The monitor never touches the recording. It is fed small, lossy copies (the
320x240 preview frame and the 8 kHz meter audio) plus the packet times the
master observer already collects, and it does a few hundred arithmetic
operations per frame.

Events are saved in the shared ``capture.signal-events`` format: one interval
per disturbance, whose ``end`` is the moment the signal recovered.
"""

import math
import sys
from array import array
from dataclasses import dataclass, field

from ._io import write_json_atomic

SCHEMA = {"schema": "capture.signal-events", "schema_version": 1}
PROVEN, SUSPECTED = "proven", "suspected"

MESSAGES = {
    "write_stall": "Nothing was being written to the master file.",
    "missing_frames": "Sound was being recorded but no video frames arrived.",
    "audio_missing": "Video was being recorded but no sound arrived.",
    "blank_video": "The picture looks blank (black). This can also be a dark scene.",
    "blue_screen": "The picture looks like a player's blue no-signal screen.",
    "frozen_video": "The picture is not changing. This can also be a still image on the tape.",
    "audio_silence": "The sound is silent. This can also be a quiet part of the tape.",
    "audio_clipping": "The sound is too loud and is being clipped. Lower the player or input level.",
    "signal_loss": "Picture and sound both look lost. Check the player and the cables.",
    "timestamp_discontinuity": "The capture timing jumped.",
}


@dataclass(frozen=True)
class SignalConfig:
    # Seconds a condition must last before it is reported / must be absent before it ends.
    stall_after: float = 2.0
    blank_after: float = 2.0
    frozen_after: float = 5.0
    silence_after: float = 10.0
    clear_after: float = 1.0
    # A suspected event that lasts this long is raised from "info" to "warning".
    prolonged_after: float = 30.0
    # Picture thresholds on 8-bit values.
    black_level: float = 24.0
    flat_deviation: float = 6.0  # luma standard deviation below this is a featureless picture
    frozen_difference: float = 0.6  # mean absolute luma change between frames
    blue_dominance: float = 60.0  # blue above red and green by at least this much
    # Sound thresholds. Silence is judged on the level with any constant offset removed
    # (RMS, in 16-bit counts): capture devices such as the USB-Live2 add a large steady
    # offset to the sound, so the raw peak never falls even with the leads unplugged.
    silence_level: float = 58.0  # about -55 dBFS RMS
    silence_peak: int = 48  # about -57 dBFS; used only when no offset-free level is given
    clip_peak: int = 32700


DEFAULT_CONFIG = SignalConfig()


@dataclass(frozen=True)
class FrameStats:
    red: float
    green: float
    blue: float
    luma: float
    deviation: float
    signature: bytes


def analyse_frame(pixels, width, height, columns=24, rows=18):
    """Summarise one RGB24 frame from a coarse grid of samples (432 by default)."""
    step_x, step_y = max(1, width // columns), max(1, height // rows)
    stride = width * 3
    red = green = blue = 0
    lumas = bytearray()
    for y in range(step_y // 2, height, step_y):
        row = pixels[y * stride : (y + 1) * stride]
        offset = (step_x // 2) * 3
        r, g, b = row[offset :: 3 * step_x], row[offset + 1 :: 3 * step_x], row[offset + 2 :: 3 * step_x]
        red, green, blue = red + sum(r), green + sum(g), blue + sum(b)
        lumas.extend((77 * rv + 150 * gv + 29 * bv) >> 8 for rv, gv, bv in zip(r, g, b, strict=True))
    count = len(lumas) or 1
    mean = sum(lumas) / count
    deviation = (sum((value - mean) ** 2 for value in lumas) / count) ** 0.5
    return FrameStats(red / count, green / count, blue / count, mean, deviation, bytes(lumas))


def analyse_audio(samples):
    """Peak of each channel of interleaved signed 16-bit stereo. Returns ``(left, right)``."""
    values = array("h")
    values.frombytes(samples[: len(samples) - len(samples) % 4])
    if sys.byteorder == "big":
        values.byteswap()
    if not values:
        return 0, 0
    left, right = values[0::2], values[1::2]
    return max(max(left), -min(left)), max(max(right), -min(right))


@dataclass
class AudioLevel:
    """One block of meter audio. ``peak`` values are raw (what clips); the rest have the
    channel's constant offset removed (what is heard)."""

    left_peak: int
    right_peak: int
    left_ac_peak: float
    right_ac_peak: float
    left_rms: float
    right_rms: float
    left_offset: float
    right_offset: float

    @property
    def loudest_rms(self):
        return max(self.left_rms, self.right_rms)


class LevelTracker:
    """Measure meter audio with each channel's constant (DC) offset removed.

    The offset is followed slowly (about a second), so it is removed without
    removing low notes. Nothing here changes what is recorded: the master keeps
    the device's samples exactly as they arrived.
    """

    def __init__(self, rate=8000, settle_seconds=1.0):
        self.rate, self.settle = rate, settle_seconds
        self.offset = [None, None]

    def feed(self, samples):
        """``samples``: interleaved signed 16-bit stereo. Returns an :class:`AudioLevel`, or ``None`` if empty."""
        values = array("h")
        values.frombytes(samples[: len(samples) - len(samples) % 4])
        if sys.byteorder == "big":
            values.byteswap()
        if not values:
            return None
        measured = []
        for channel in (0, 1):
            data = values[channel::2]
            mean = sum(data) / len(data)
            if self.offset[channel] is None:
                self.offset[channel] = mean
            else:
                weight = min(1.0, len(data) / (self.rate * self.settle))
                self.offset[channel] += (mean - self.offset[channel]) * weight
            offset = self.offset[channel]
            # sum((x - o)^2) = sum(x^2) - 2 o sum(x) + n o^2, without a Python-level loop per sample
            squares = sum(map(int.__mul__, data, data)) - 2 * offset * mean * len(data) + len(data) * offset * offset
            highest, lowest = max(data), min(data)
            measured.append((max(highest, -lowest), max(highest - offset, offset - lowest),
                             math.sqrt(max(0.0, squares) / len(data)), offset))  # fmt: skip
        (lp, lac, lrms, lo), (rp, rac, rrms, ro) = measured
        return AudioLevel(lp, rp, lac, rac, lrms, rrms, lo, ro)


@dataclass
class Event:
    id: str
    kind: str
    start: float
    end: float | None
    severity: str
    source: str
    confidence: float | None
    message: str
    detail: dict = field(default_factory=dict)

    def as_dict(self):
        return {
            "id": self.id,
            "kind": self.kind,
            "start": round(self.start, 3),
            "end": None if self.end is None else round(self.end, 3),
            "severity": self.severity,
            "source": self.source,
            "confidence": self.confidence,
            "message": self.message,
            "detail": self.detail,
        }


class _Condition:
    """Turn a per-sample true/false into one event with a real beginning and end."""

    def __init__(self, kind, after, clear_after):
        self.kind, self.after, self.clear_after = kind, after, clear_after
        self.since = self.last_true = self.event = None
        self.seen = self.held = 0  # samples since ``since``, and how many of them were true

    def update(self, now, active):
        """Returns "start", "end" or None. ``self.since`` is when the condition began."""
        if self.since is not None:
            self.seen += 1
        if active:
            if self.since is None:
                self.since, self.seen, self.held = now, 1, 0
            self.held += 1
            self.last_true = now
            if self.event is None and now - self.since >= self.after:
                # Brief dropouts are tolerated, but an occasional matching sample is not a
                # disturbance: it must have held for most of the waiting time.
                if self.held >= 0.8 * self.seen:
                    return "start"
                self.since, self.seen, self.held = now, 1, 1
        elif self.since is not None and now - self.last_true >= self.clear_after:
            ended = "end" if self.event is not None else None
            self.since = None
            return ended
        return None


class SignalMonitor:
    """Collect disturbance events for one recording.

    Times passed in are seconds since the recording started. ``on_change`` is
    called with ``(event, "started" | "updated" | "ended")`` for the user interface.
    """

    def __init__(self, config=DEFAULT_CONFIG, on_change=None):
        self.config, self.on_change = config, on_change
        self.events = []
        c = config
        self._conditions = {
            "write_stall": _Condition("write_stall", 0.0, 0.0),
            "missing_frames": _Condition("missing_frames", 0.0, 0.0),
            "audio_missing": _Condition("audio_missing", 0.0, 0.0),
            "blank_video": _Condition("blank_video", c.blank_after, c.clear_after),
            "blue_screen": _Condition("blue_screen", c.blank_after, c.clear_after),
            "frozen_video": _Condition("frozen_video", c.frozen_after, c.clear_after),
            "audio_silence": _Condition("audio_silence", c.silence_after, c.clear_after),
            "audio_clipping": _Condition("audio_clipping", 0.0, c.clear_after),
            "signal_loss": _Condition("signal_loss", c.blank_after, c.clear_after),
        }
        self._previous_signature = None
        self._progress = {}  # track -> (newest pts on disk, time it last advanced)
        self._picture_lost = self._silent = False

    # ------------------------------------------------------------ inputs

    def master_progress(self, now, video_pts, audio_pts):
        """Feed the newest packet time seen ON DISK for each track (None if none yet)."""
        for track, pts in (("video", video_pts), ("audio", audio_pts)):
            last = self._progress.get(track)
            if last is None or (pts is not None and (last[0] is None or pts > last[0])):
                self._progress[track] = (pts, now)
        idle = {track: now - self._progress[track][1] for track in ("video", "audio")}
        limit = self.config.stall_after
        video, audio = idle["video"] > limit, idle["audio"] > limit
        # Each event starts when its track last advanced, not when the limit was crossed.
        self._apply("write_stall", now, video and audio, PROVEN, "severe", 1.0, started=now - min(idle.values()))
        self._apply("missing_frames", now, video and not audio, PROVEN, "severe", 1.0, started=now - idle["video"])
        self._apply("audio_missing", now, audio and not video, PROVEN, "severe", 1.0, started=now - idle["audio"])

    def video_frame(self, now, stats):
        """Feed one analysed preview frame. Missing preview frames prove nothing and are fine."""
        c = self.config
        flat = stats.deviation < c.flat_deviation
        blue = flat and stats.blue - max(stats.red, stats.green) >= c.blue_dominance
        blank = flat and stats.luma < c.black_level and not blue
        frozen = False
        if self._previous_signature is not None and len(self._previous_signature) == len(stats.signature):
            difference = sum(abs(a - b) for a, b in zip(stats.signature, self._previous_signature, strict=True))
            frozen = difference / max(1, len(stats.signature)) < c.frozen_difference
        self._previous_signature = stats.signature
        detail = {"luma": round(stats.luma, 1), "deviation": round(stats.deviation, 1)}
        self._apply("blank_video", now, blank, SUSPECTED, "info", 0.5, detail)
        self._apply("blue_screen", now, blue, SUSPECTED, "warning", 0.8, detail)
        # A blank or blue picture is frozen too; report it once, as what it most looks like.
        self._apply("frozen_video", now, frozen and not blank and not blue, SUSPECTED, "info", 0.4, detail)
        self._picture_lost = blank or blue
        self._combined(now)

    def audio_levels(self, now, left_peak, right_peak, level=None):
        """Feed one block of meter audio: the raw peak of each channel and, when measured,
        its offset-free ``level`` (RMS counts). Clipping is judged on the raw peak, silence on the level."""
        c = self.config
        loudest = max(left_peak, right_peak)
        detail = {"left_peak": left_peak, "right_peak": right_peak}
        if level is None:
            self._silent = loudest < c.silence_peak
        else:
            self._silent = level < c.silence_level
            detail["level_rms"] = round(level, 1)
        self._apply("audio_silence", now, self._silent, SUSPECTED, "info", 0.4, detail)
        self._apply("audio_clipping", now, loudest >= c.clip_peak, PROVEN, "warning", 1.0, detail)
        self._combined(now)

    def point_event(self, now, kind, severity="warning", certainty=PROVEN, confidence=1.0, detail=None):
        """Record something that happens at one instant, such as a timestamp jump."""
        event = self._new(kind, now, severity, certainty, confidence, detail or {})
        event.end = now
        self._notify(event, "ended")
        return event

    def finish(self, now):
        """Close the list at the end of the recording. Open events keep ``end`` null: the
        disturbance had not recovered when recording stopped."""
        for condition in self._conditions.values():
            if condition.event is not None:
                condition.event.detail["ongoing_at_stop"] = True
                condition.event.detail["seconds_until_stop"] = round(now - condition.event.start, 3)
        return self.as_dict()

    # ------------------------------------------------------------ outputs

    def active(self):
        return [condition.event for condition in self._conditions.values() if condition.event is not None]

    def as_dict(self):
        # Until the monitor is driven by master packet times, times are capture-clock seconds.
        return {**SCHEMA, "timebase": "capture_clock", "events": [event.as_dict() for event in self.events]}

    def save(self, path):
        write_json_atomic(path, self.as_dict())

    # ------------------------------------------------------------ internals

    def _combined(self, now):
        self._apply("signal_loss", now, self._picture_lost and self._silent, SUSPECTED, "warning", 0.8)

    def _new(self, kind, start, severity, certainty, confidence, detail):
        event = Event(
            f"{kind}-{len(self.events) + 1}",
            kind,
            start,
            None,
            severity,
            "capture.reliability.signal_events",
            confidence,
            MESSAGES.get(kind, kind.replace("_", " ").capitalize() + "."),
            {"certainty": certainty, **detail},
        )
        self.events.append(event)
        return event

    def _notify(self, event, change):
        if self.on_change:
            self.on_change(event, change)

    def _apply(self, kind, now, active, certainty, severity, confidence, detail=None, started=None):
        condition = self._conditions[kind]
        if started is not None and active and condition.since is None:
            condition.since = started
        change = condition.update(now, bool(active))
        if change == "start":
            condition.event = self._new(kind, condition.since, severity, certainty, confidence, detail or {})
            self._notify(condition.event, "started")
        elif change == "end":
            event, condition.event = condition.event, None
            # With a clearing delay, the disturbance ended when it was last seen, not when the delay ran out.
            event.end = condition.last_true if condition.clear_after else now
            self._notify(event, "ended")
        elif (
            condition.event is not None
            and certainty == SUSPECTED
            and condition.event.severity == "info"
            and now - condition.event.start >= self.config.prolonged_after
        ):
            condition.event.severity = "warning"
            condition.event.detail["prolonged"] = True
            self._notify(condition.event, "updated")
