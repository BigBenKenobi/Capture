"""Numbers for the live capture health display (plan section 2.1).

:class:`HealthTracker` is fed the packet records the master observer already
reads from the growing master file, so everything it reports about frames,
samples and timing describes what is actually on disk. Each packet costs a few
additions; nothing here reads the master or the devices.

Frame loss is reported in two separate ways and they must not be merged:

* ``missing_frames`` is proven: a gap in the stored video timestamps.
* ``suspected_repeats`` comes from the picture not changing, which is also what
  a still image on the tape looks like.
"""

import math
from collections import deque
from dataclasses import asdict, dataclass, field

FRAME_SECONDS = 1 / 25  # PAL
SAMPLE_RATE = 48000
BYTES_PER_SAMPLE_PAIR = 4  # 16-bit stereo
# Same cadence tolerances as the recorder's final audit.
VIDEO_GAP_TOLERANCE = 0.020
AUDIO_GAP_TOLERANCE = 0.005
WINDOW_SECONDS = 5.0


@dataclass
class HealthSnapshot:
    elapsed_seconds: float
    master_bytes: int | None
    write_bytes_per_second: float | None
    seconds_since_last_write: float | None
    disk_free_bytes: int | None
    recording_seconds_remaining: float | None
    disk_level: str | None
    video_frames: int
    video_seconds: float
    audio_sample_pairs: int
    audio_seconds: float
    frames_per_second: float | None
    missing_frames: int  # proven, from stored timestamps
    suspected_repeats: int  # from picture analysis; may be a still image
    timestamp_discontinuities: int
    audio_clock_deviation_seconds: float | None
    audio_video_offset_change_seconds: float | None
    left_peak_dbfs: float | None
    right_peak_dbfs: float | None
    clipping: bool
    silent: bool
    active_signal_events: list = field(default_factory=list)
    device_connected: bool | None = None

    def as_dict(self):
        return asdict(self)


def dbfs(peak):
    """16-bit peak to dBFS; ``None`` for digital silence."""
    return None if not peak or peak <= 0 else round(20 * math.log10(min(peak, 32768) / 32768), 1)


class HealthTracker:
    def __init__(self):
        self.video_frames = self.audio_bytes = 0
        self.missing_frames = self.discontinuities = 0
        self._first = {}  # stream -> first pts
        self._end = {}  # stream -> end of the newest packet
        self._last_pts = {}
        self._last_observed = None
        self._recent_video = deque()  # pts of recent frames, for the measured frame rate
        self._sizes = deque()  # (time, master bytes)
        self._peaks = (None, None)
        self._raw_peak = self._level = None
        self.new_discontinuities = []  # (stream, pts, gap); drained by the caller for the event list

    def packet(self, stream, pts, duration, size, observed_at=None):
        """Record one stored master packet (stream 0 = video, 1 = audio), times in seconds."""
        pts, duration = float(pts), float(duration or 0)
        last, end = self._last_pts.get(stream), self._end.get(stream)
        if last is not None:
            gap = pts - end
            tolerance = VIDEO_GAP_TOLERANCE if stream == 0 else AUDIO_GAP_TOLERANCE
            if pts <= last or abs(gap) > tolerance:
                self.discontinuities += 1
                self.new_discontinuities.append((stream, pts, gap))
                if stream == 0 and gap > FRAME_SECONDS / 2:
                    self.missing_frames += round(gap / FRAME_SECONDS)
        self._first.setdefault(stream, pts)
        self._last_pts[stream] = pts
        self._end[stream] = pts + (duration if duration else (FRAME_SECONDS if stream == 0 else 0))
        if stream == 0:
            self.video_frames += 1
            self._recent_video.append(pts)
            while len(self._recent_video) > 2 and pts - self._recent_video[0] > WINDOW_SECONDS:
                self._recent_video.popleft()
        else:
            self.audio_bytes += int(size)
        if observed_at is not None:
            self._last_observed = observed_at

    def levels(self, left_peak, right_peak, raw_peak=None, level=None):
        """The newest meter block: the peak of each channel as heard (offset removed when the
        caller measured it), the loudest raw peak (what clips) and the offset-free RMS level."""
        self._peaks = (left_peak, right_peak)
        self._raw_peak, self._level = raw_peak, level

    def _span(self, stream):
        return self._end[stream] - self._first[stream] if stream in self._first else 0.0

    def snapshot(
        self,
        now,
        master_bytes=None,
        disk=None,
        signal=None,
        device_connected=None,
        clip_peak=32700,
        silence_peak=48,
        silence_level=58.0,
    ):
        """``disk`` is a :class:`~capture.reliability.disk.DiskStatus`; ``signal`` a ``SignalMonitor``."""
        rate = None
        if master_bytes is not None:
            self._sizes.append((now, master_bytes))
            while len(self._sizes) > 2 and now - self._sizes[1][0] >= WINDOW_SECONDS:
                self._sizes.popleft()
            (start, first), (end, last) = self._sizes[0], self._sizes[-1]
            if end > start:
                rate = (last - first) / (end - start)
        fps = None
        if len(self._recent_video) >= 2 and self._recent_video[-1] > self._recent_video[0]:
            fps = (len(self._recent_video) - 1) / (self._recent_video[-1] - self._recent_video[0])
        pairs = self.audio_bytes // BYTES_PER_SAMPLE_PAIR
        deviation = offset_change = None
        if 1 in self._first:
            deviation = self._span(1) - pairs / SAMPLE_RATE
            if 0 in self._first:
                offset_change = (self._end[1] - self._end[0]) - (self._first[1] - self._first[0])
        active = signal.active() if signal is not None else []
        left, right = self._peaks
        loudest = max((peak for peak in self._peaks if peak is not None), default=None)
        clipped = self._raw_peak if self._raw_peak is not None else loudest  # Clipping is about the raw samples.
        return HealthSnapshot(
            elapsed_seconds=now,
            master_bytes=master_bytes,
            write_bytes_per_second=rate,
            seconds_since_last_write=None if self._last_observed is None else max(0.0, now - self._last_observed),
            disk_free_bytes=getattr(disk, "free_bytes", None),
            recording_seconds_remaining=getattr(disk, "seconds_remaining", None),
            disk_level=getattr(disk, "level", None),
            video_frames=self.video_frames,
            video_seconds=self._span(0),
            audio_sample_pairs=pairs,
            audio_seconds=pairs / SAMPLE_RATE,
            frames_per_second=fps,
            missing_frames=self.missing_frames,
            suspected_repeats=sum(1 for event in getattr(signal, "events", []) if event.kind == "frozen_video"),
            timestamp_discontinuities=self.discontinuities,
            audio_clock_deviation_seconds=deviation,
            audio_video_offset_change_seconds=offset_change,
            left_peak_dbfs=dbfs(left),
            right_peak_dbfs=dbfs(right),
            clipping=clipped is not None and clipped >= clip_peak,
            silent=(self._level < silence_level)
            if self._level is not None
            else (loudest is not None and loudest < silence_peak),
            active_signal_events=[
                {
                    "kind": event.kind,
                    "severity": event.severity,
                    "certainty": event.detail.get("certainty"),
                    "message": event.message,
                    "since": event.start,
                }
                for event in active
            ],
            device_connected=device_connected,
        )
