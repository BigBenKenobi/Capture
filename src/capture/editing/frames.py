"""What the master actually contains: its streams, the real time of every frame, and where
every audio sample sits.

A preservation master keeps the capture device's own timestamps, so frame
``n`` is *not* exactly ``n / 25`` seconds in: over a three-hour tape the
difference can exceed a frame.  Frame-accurate cutting therefore uses the real
presentation time of each frame.

Sound is cut by sample number, not by timestamp.  Matroska stores packet
times in whole milliseconds, so a cut made on timestamps can land up to half a
millisecond (24 samples) off depending on where decoding happened to start.
Instead the index records how many samples each audio packet holds, and a time
is converted to one definite sample number.  Two programmes that share a cut
point therefore share no sample and lose none.

The index is read once from the capture evidence (``packets.jsonl``, when it
is complete) or from the master's packet list with ffprobe, and cached in
``previews/frame-index.json``.  The master is only ever opened for reading.
"""

from __future__ import annotations

import json
import subprocess
from bisect import bisect_right
from dataclasses import dataclass, field
from fractions import Fraction
from itertools import accumulate
from pathlib import Path

from capture.library._io import atomic_write_text, read_json
from capture.library.layout import SessionPaths

INDEX_NAME = "frame-index.json"
INDEX_SCHEMA_VERSION = 2
PCM_BYTES = {"pcm_s16le": 2, "pcm_s24le": 3, "pcm_s32le": 4}
MICRO = 1_000_000


class MasterError(RuntimeError):
    """The master cannot be read as needed; the message is written for the person editing."""


def _micro(value) -> int | None:
    try:
        return round(Fraction(str(value)) * MICRO)
    except (ValueError, ZeroDivisionError, TypeError):
        return None


@dataclass(frozen=True)
class MasterInfo:
    path: Path
    size: int
    mtime_ns: int
    frame_rate: Fraction
    width: int
    height: int
    pix_fmt: str
    field_order: str
    sample_aspect_ratio: str
    colour: tuple[tuple[str, str], ...]
    video_codec: str
    video_start_us: int
    has_audio: bool
    audio_codec: str = ""
    sample_rate: int = 0
    channels: int = 0
    audio_start_us: int | None = None
    duration_us: int | None = None
    video_index: int = 0
    audio_index: int = 1
    start_us: int = 0  # container start time: FFmpeg's -ss counts from here, not from zero

    @property
    def frame_us(self) -> int:
        """Nominal length of one frame in microseconds."""
        return round(MICRO / self.frame_rate)

    @property
    def block_bytes(self) -> int:
        """Bytes of one audio sample across all channels, or 0 when the sound is not plain PCM."""
        return PCM_BYTES.get(self.audio_codec, 0) * self.channels

    def stat_key(self) -> tuple[int, int]:
        return (self.size, self.mtime_ns)


def probe_master(master: Path | str, ffprobe: str = "ffprobe") -> MasterInfo:
    master = Path(master)
    try:
        status = master.stat()
        raw = subprocess.run(
            [ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(master)],
            capture_output=True,
            check=True,
            text=True,
        ).stdout
        data = json.loads(raw)
    except FileNotFoundError as error:
        raise MasterError(f"Cannot read {master.name}: {error.filename or ffprobe} was not found.") from error
    except (OSError, subprocess.CalledProcessError, ValueError) as error:
        detail = getattr(error, "stderr", "") or str(error)
        raise MasterError(f"Cannot read {master.name}: {detail.strip()}") from error
    video = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
    audio = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), None)
    if video is None:
        raise MasterError(f"{master.name} has no video.")
    try:
        rate = Fraction(video.get("r_frame_rate") or video.get("avg_frame_rate") or "25/1")
    except (ValueError, ZeroDivisionError):
        rate = Fraction(25)
    colour = tuple(
        (key, str(video[key]))
        for key in ("color_range", "color_space", "color_transfer", "color_primaries")
        if video.get(key) and video[key] != "unknown"
    )
    return MasterInfo(
        path=master,
        size=status.st_size,
        mtime_ns=status.st_mtime_ns,
        frame_rate=rate or Fraction(25),
        width=int(video.get("width") or 0),
        height=int(video.get("height") or 0),
        pix_fmt=str(video.get("pix_fmt") or ""),
        field_order=str(video.get("field_order") or "unknown"),
        sample_aspect_ratio=str(video.get("sample_aspect_ratio") or ""),
        colour=colour,
        video_codec=str(video.get("codec_name") or ""),
        video_start_us=_micro(video.get("start_time")) or 0,
        has_audio=audio is not None,
        audio_codec=str(audio.get("codec_name") or "") if audio else "",
        sample_rate=int(audio.get("sample_rate") or 0) if audio else 0,
        channels=int(audio.get("channels") or 0) if audio else 0,
        audio_start_us=_micro(audio.get("start_time")) if audio else None,
        duration_us=_micro(data.get("format", {}).get("duration")),
        video_index=int(video.get("index") or 0),
        audio_index=int(audio.get("index") or 0) if audio else -1,
        start_us=_micro(data.get("format", {}).get("start_time")) or 0,
    )


@dataclass
class FrameIndex:
    """Times (microseconds) of every video frame, and the size of every audio packet, of a master."""

    pts_us: list[int]
    frame_us: int
    source: str = ""
    problems: list[str] = field(default_factory=list)
    audio_pts_us: list[int] = field(default_factory=list)
    audio_samples: list[int] = field(default_factory=list)
    sample_rate: int = 0
    _before: list[int] = field(default_factory=list, repr=False)

    WINDOW = 32  # audio packets either side used to undo millisecond rounding

    @property
    def count(self) -> int:
        return len(self.pts_us)

    def time_of(self, frame: int) -> int:
        """Start time of ``frame``; ``frame == count`` gives the end of the last frame."""
        if not 0 <= frame <= self.count or not self.count:
            raise MasterError(f"Frame {frame} is outside the recording ({self.count} frames).")
        if frame == self.count:
            return self.pts_us[-1] + self.frame_us
        return self.pts_us[frame]

    def cut_before(self, frame: int) -> int:
        """A time safely between frame ``frame - 1`` and ``frame``: where to cut the picture."""
        if frame <= 0:
            return self.pts_us[0] - self.frame_us // 2
        if frame >= self.count:
            return self.pts_us[-1] + self.frame_us // 2
        return (self.pts_us[frame - 1] + self.pts_us[frame]) // 2

    def frame_at(self, time_us: int) -> int:
        """The frame on screen at ``time_us``."""
        return min(max(bisect_right(self.pts_us, time_us) - 1, 0), max(self.count - 1, 0))

    def irregular_frames(self, tolerance: float = 0.5) -> list[int]:
        """Frames whose gap from the previous frame is off by more than ``tolerance`` of a frame."""
        limit = self.frame_us * tolerance
        return [n for n in range(1, self.count) if abs(self.pts_us[n] - self.pts_us[n - 1] - self.frame_us) > limit]

    # ----------------------------------------------------------------- sound
    @property
    def samples_before(self) -> list[int]:
        """``samples_before[k]`` is the number of samples ahead of audio packet ``k``; one extra
        entry at the end holds the total."""
        if len(self._before) != len(self.audio_samples) + 1:
            self._before = [0, *accumulate(self.audio_samples)]
        return self._before

    @property
    def total_samples(self) -> int:
        return self.samples_before[-1]

    def packet_time(self, packet: int) -> Fraction:
        """Best estimate of the true start time of an audio packet, in microseconds.

        The stored time is rounded to a millisecond.  Each neighbour's stored time, moved by the
        samples between them, bounds the true time to within half a millisecond; the middle of
        the range all neighbours agree on is used.  Across a break in the sound the neighbours
        disagree, and the packet's own stored time is used instead.
        """
        before = self.samples_before
        first, last = max(packet - self.WINDOW, 0), min(packet + self.WINDOW, len(self.audio_pts_us) - 1)
        scale = Fraction(MICRO, self.sample_rate)
        guesses = [self.audio_pts_us[i] - (before[i] - before[packet]) * scale for i in range(first, last + 1)]
        if max(guesses) - min(guesses) > 2000:
            return Fraction(self.audio_pts_us[packet])
        return (max(guesses) + min(guesses)) / 2

    def sample_at(self, time_us: int) -> int:
        """The number of the audio sample playing at ``time_us`` (0 = first sample of the master)."""
        if not self.audio_pts_us or not self.sample_rate:
            return 0
        packet = min(max(bisect_right(self.audio_pts_us, time_us) - 1, 0), len(self.audio_pts_us) - 1)
        offset = round((time_us - self.packet_time(packet)) * self.sample_rate / MICRO)
        return min(max(self.samples_before[packet] + offset, 0), self.total_samples)

    def time_of_sample(self, sample: int) -> int:
        """Where a sample sits on the master's clock, in microseconds."""
        packet = min(max(bisect_right(self.samples_before, sample) - 1, 0), len(self.audio_pts_us) - 1)
        within = Fraction((sample - self.samples_before[packet]) * MICRO, self.sample_rate)
        return round(self.packet_time(packet) + within)

    def packet_with_pts(self, pts_us: int) -> int:
        """The audio packet stored with (very nearly) this time; used to see where a seek landed."""
        position = bisect_right(self.audio_pts_us, pts_us)
        near = [k for k in (position - 1, position) if 0 <= k < len(self.audio_pts_us)]
        best = min(near, key=lambda k: abs(self.audio_pts_us[k] - pts_us))
        others = [abs(self.audio_pts_us[k] - pts_us) for k in near if k != best]
        if abs(self.audio_pts_us[best] - pts_us) > 1500 or any(o <= 1500 for o in others):
            raise MasterError("The audio packets of this master could not be matched to its index.")
        return best


def _packets_from_evidence(path: Path, info: MasterInfo) -> tuple[list[int], list[int], list[int]] | None:
    """Packet times and sizes from ``packets.jsonl`` (recorded by the capture engine), if complete."""
    video: list[int] = []
    audio: list[int] = []
    sizes: list[int] = []
    try:
        with path.open(encoding="utf-8") as source:
            for line in source:
                packet = json.loads(line)
                stream, time = int(packet["stream_index"]), _micro(packet["pts_time"])
                if time is None:
                    return None
                if stream == info.video_index:
                    video.append(time)
                elif stream == info.audio_index:
                    audio.append(time)
                    sizes.append(int(packet["size"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return video, audio, sizes


def _packets_from_ffprobe(master: Path, info: MasterInfo, ffprobe: str) -> tuple[list[int], list[int], list[int]]:
    command = [ffprobe, "-v", "error", "-show_entries", "packet=stream_index,pts_time,size", "-of", "compact=p=0",
               str(master)]  # fmt: skip
    video: list[int] = []
    audio: list[int] = []
    sizes: list[int] = []
    try:
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) as process:
            assert process.stdout is not None
            for line in process.stdout:
                fields = dict(item.split("=", 1) for item in line.strip().split("|") if "=" in item)
                try:
                    stream, time = int(fields["stream_index"]), _micro(fields["pts_time"])
                    if time is None:
                        continue
                    if stream == info.video_index:
                        video.append(time)
                    elif stream == info.audio_index:
                        audio.append(time)
                        sizes.append(int(fields["size"]))
                except (KeyError, ValueError):
                    continue
        if process.returncode:
            raise MasterError(f"Cannot index {master.name}: ffprobe stopped with an error.")
    except FileNotFoundError as error:
        raise MasterError(f"Cannot index {master.name}: {ffprobe} was not found.") from error
    return video, audio, sizes


def _tail(master: Path, info: MasterInfo, ffprobe: str) -> tuple[int | None, int | None]:
    """Times of the last video and last audio packet, read from the end of the master only."""
    start = max((info.duration_us or 0) - 3 * MICRO, 0) / MICRO
    command = [ffprobe, "-v", "error", "-read_intervals", f"{start:.3f}%", "-show_entries",
               "packet=stream_index,pts_time", "-of", "compact=p=0", str(master)]  # fmt: skip
    last: dict[int, int] = {}
    try:
        listing = subprocess.run(command, capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None, None
    for line in listing.splitlines():
        fields = dict(item.split("=", 1) for item in line.strip().split("|") if "=" in item)
        try:
            time = _micro(fields["pts_time"])
            if time is not None:
                last[int(fields["stream_index"])] = max(time, last.get(int(fields["stream_index"]), time))
        except (KeyError, ValueError):
            continue
    return last.get(info.video_index), last.get(info.audio_index)


def load_frame_index(
    session_root: Path | str, info: MasterInfo | None = None, use_cache: bool = True, ffprobe: str = "ffprobe"
) -> FrameIndex:
    """The index of a session's master, from cache, capture evidence or (slowest) the master itself."""
    paths = SessionPaths(session_root)
    info = info or probe_master(paths.master, ffprobe)
    if info.has_audio and not info.block_bytes:
        raise MasterError(
            f"The sound in {paths.master.name} is {info.audio_codec}, not PCM, so it cannot be cut exactly."
        )
    cache = paths.previews_dir / INDEX_NAME

    def build(video, audio, sizes, source):
        block = info.block_bytes or 1
        return FrameIndex(video, info.frame_us, source, [], audio, [size // block for size in sizes], info.sample_rate)

    if use_cache:
        stored = read_json(cache)
        if (
            isinstance(stored, dict)
            and stored.get("schema_version") == INDEX_SCHEMA_VERSION
            and stored.get("master_size") == info.size
            and stored.get("master_mtime_ns") == info.mtime_ns
            and isinstance(stored.get("pts_us"), list)
            and stored["pts_us"]
            and isinstance(stored.get("audio_pts_us"), list)
            and isinstance(stored.get("audio_bytes"), list)
        ):
            return build(stored["pts_us"], stored["audio_pts_us"], stored["audio_bytes"], stored.get("source", "cache"))
    packets = None
    source = "master packet list"
    evidence = paths.find("packets.jsonl")
    if evidence is not None:
        candidate = _packets_from_evidence(evidence, info)
        # The evidence is written while recording, so it is trusted only when its first and last
        # packets are exactly the master's first and last packets (the tail is read from the file).
        if (
            candidate
            and candidate[0]
            and candidate[0] == sorted(candidate[0])
            and candidate[1] == sorted(candidate[1])
            and abs(candidate[0][0] - info.video_start_us) <= 1000
            and (not info.has_audio or (candidate[1] and abs(candidate[1][0] - (info.audio_start_us or 0)) <= 1000))
            and _tail(paths.master, info, ffprobe) == (candidate[0][-1], candidate[1][-1] if candidate[1] else None)
        ):
            packets, source = candidate, "capture evidence (packets.jsonl)"
    if packets is None:
        packets = _packets_from_ffprobe(paths.master, info, ffprobe)
    video, audio, sizes = packets
    if video != sorted(video):
        video = sorted(video)
    if not video:
        raise MasterError(f"{paths.master.name} has no video frames.")
    if info.has_audio and (not audio or audio != sorted(audio)):
        raise MasterError(f"The audio packets of {paths.master.name} are missing or out of order.")
    index = build(video, audio, sizes, source)
    try:
        atomic_write_text(
            cache,
            json.dumps(
                {
                    "schema": "capture.frame-index",
                    "schema_version": INDEX_SCHEMA_VERSION,
                    "master_size": info.size,
                    "master_mtime_ns": info.mtime_ns,
                    "source": source,
                    "time_base": "1/1000000",
                    "pts_us": video,
                    "audio_pts_us": audio,
                    "audio_bytes": sizes,
                },
                separators=(",", ":"),
            ),
        )
    except OSError as error:  # a read-only library can still be edited and exported elsewhere
        index.problems.append(f"The frame index could not be cached: {error}")
    return index
