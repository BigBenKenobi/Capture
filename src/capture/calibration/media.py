"""Read-only access to a recording for analysis.

Everything here opens the master for reading only and writes nothing next to it.

Times returned by this module are seconds on the *master timeline*: zero is the first
video frame. Windows are cut half a frame before a frame boundary so the first decoded
frame and the first decoded audio sample are both known exactly, without assuming the
audio and video tracks start at the same instant.
"""

from __future__ import annotations

import json
import math
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

import numpy as np

FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"


class MediaError(RuntimeError):
    pass


@dataclass(frozen=True)
class MediaInfo:
    path: Path
    duration: float  # Seconds of video.
    fps: Fraction
    width: int
    height: int
    video_start: float  # Container timestamp of the first video frame.
    audio_start: float | None  # Container timestamp of the first audio sample.
    format_start: float
    sample_rate: int | None
    channels: int | None
    field_order_tag: str  # What the container claims; evidence, not proof.

    @property
    def has_audio(self) -> bool:
        return self.sample_rate is not None

    @property
    def frame_count(self) -> int:
        return int(round(self.duration * self.fps))


def _number(value, default=0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def probe(path) -> MediaInfo:
    path = Path(path)
    try:
        output = subprocess.run(
            [FFPROBE, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
            capture_output=True,
            check=True,
            timeout=60,
        ).stdout
    except FileNotFoundError as error:
        raise MediaError("ffprobe was not found. Install FFmpeg to analyse recordings.") from error
    except subprocess.CalledProcessError as error:
        raise MediaError(f"{path.name} could not be read: {error.stderr.decode(errors='replace').strip()}") from error
    except subprocess.TimeoutExpired as error:
        raise MediaError(f"{path.name} could not be read: ffprobe did not answer.") from error
    data = json.loads(output)
    streams = data.get("streams", [])
    video = next((stream for stream in streams if stream.get("codec_type") == "video"), None)
    audio = next((stream for stream in streams if stream.get("codec_type") == "audio"), None)
    if video is None:
        raise MediaError(f"{path.name} has no video track.")
    rate = video.get("avg_frame_rate") or video.get("r_frame_rate") or "0/1"
    try:
        fps = Fraction(rate)
    except (ValueError, ZeroDivisionError):
        fps = Fraction(0)
    if fps <= 0:
        try:
            fps = Fraction(video.get("r_frame_rate", "25/1"))
        except (ValueError, ZeroDivisionError):
            fps = Fraction(25)
    container = data.get("format", {})
    format_start = _number(container.get("start_time"))
    video_start = _number(video.get("start_time"), format_start)
    duration = _number(video.get("duration"), 0.0)
    if duration <= 0:
        duration = max(0.0, _number(container.get("duration")) - (video_start - format_start))
    return MediaInfo(
        path=path,
        duration=duration,
        fps=fps,
        width=int(video["width"]),
        height=int(video["height"]),
        video_start=video_start,
        audio_start=_number(audio.get("start_time"), format_start) if audio else None,
        format_start=format_start,
        sample_rate=int(audio["sample_rate"]) if audio else None,
        channels=int(audio["channels"]) if audio else None,
        field_order_tag=str(video.get("field_order", "unknown")),
    )


@dataclass(frozen=True)
class Window:
    """A stretch of the recording, aligned to whole frames."""

    first_frame: int
    frames: int
    fps: Fraction
    seek: float  # Value for ffmpeg's input -ss.
    audio_origin: float  # Master-timeline time of the first decoded audio sample.

    @property
    def start(self) -> float:
        return float(self.first_frame / self.fps)

    @property
    def length(self) -> float:
        return float(self.frames / self.fps)

    def frame_time(self, index: int) -> float:
        return float((self.first_frame + index) / self.fps)


def window(info: MediaInfo, start: float = 0.0, length: float | None = None) -> Window:
    total = info.frame_count
    first = min(max(0, math.floor(start * info.fps + 1e-9)), max(0, total - 1))
    frames = total - first if length is None else min(total - first, max(1, math.ceil(length * info.fps - 1e-9)))
    lead = info.video_start - info.format_start
    seek = max(0.0, lead + float((first - Fraction(1, 2)) / info.fps))
    return Window(first_frame=first, frames=max(1, frames), fps=info.fps, seek=seek, audio_origin=seek - lead)


def spread_windows(info: MediaInfo, count: int, length: float) -> list[Window]:
    """``count`` windows of ``length`` seconds spread evenly from the beginning to the end."""
    if info.duration <= length * count or count <= 1:
        return [window(info, 0.0, None if count > 1 or info.duration <= length else length)]
    step = (info.duration - length) / (count - 1)
    return [window(info, index * step, length) for index in range(count)]


def _stream(command: list[str], size: int, what: str) -> Iterator[bytes]:
    """Yield ``size``-byte reads (the last may be shorter) from an FFmpeg pipe.

    If the consumer stops early the decoder is stopped rather than left running; a decoder
    that fails is reported instead of being mistaken for a short recording.
    """
    try:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
    except FileNotFoundError as error:
        raise MediaError("ffmpeg was not found. Install FFmpeg to analyse recordings.") from error
    finished = False
    try:
        while True:
            data = process.stdout.read(size)
            if data:
                yield data
            if len(data) < size:
                finished = True
                break
    finally:
        if not finished:
            process.kill()
        process.stdout.close()
        errors = process.stderr.read().decode(errors="replace").strip()
        process.stderr.close()
        code = process.wait()
        if finished and code != 0:
            raise MediaError(f"FFmpeg could not decode {what}: {errors[-500:] or 'unknown error'}")


def read_frames(
    info: MediaInfo,
    span: Window | None = None,
    width: int | None = None,
    height: int | None = None,
    pixel_format: str = "gray",
) -> Iterator[np.ndarray]:
    """Decode frames as arrays: ``(height, width)`` for gray, ``(3, height, width)`` for yuv444p.

    Scaling horizontally keeps every scan line, so fields stay separable. Only pass
    ``height`` when field structure does not matter.
    """
    if pixel_format not in ("gray", "yuv444p"):
        raise ValueError("pixel_format must be gray or yuv444p")
    span = span or window(info)
    out_width, out_height = width or info.width, height or info.height
    filters = []
    if (out_width, out_height) != (info.width, info.height):
        filters.append(f"scale={out_width}:{out_height}:flags=area")
    filters.append(f"format={pixel_format}")
    command = [FFMPEG, "-v", "error", "-nostdin"]
    if span.seek > 0:
        command += ["-ss", f"{span.seek:.6f}"]
    command += [
        "-i",
        str(info.path),
        "-map",
        "0:v:0",
        "-frames:v",
        str(span.frames),
        "-vf",
        ",".join(filters),
        "-fps_mode",
        "passthrough",
        "-f",
        "rawvideo",
        "pipe:1",
    ]
    planes = 3 if pixel_format == "yuv444p" else 1
    size = out_width * out_height * planes
    for data in _stream(command, size, f"video from {info.path.name}"):
        if len(data) == size:
            frame = np.frombuffer(data, dtype=np.uint8)
            yield frame.reshape((planes, out_height, out_width) if planes == 3 else (out_height, out_width))


def read_audio(info: MediaInfo, span: Window | None = None, block_seconds: float | None = None):
    """Decode audio as int16 ``(samples, channels)``.

    With ``block_seconds`` this yields ``(first_sample_time, array)`` blocks, so a whole tape
    never has to fit in memory. Without it, it returns ``(first_sample_time, array)`` for the
    window. Gaps before the first audio sample are filled with silence so sample positions
    stay true to the timeline.
    """
    if not info.has_audio:
        raise MediaError(f"{info.path.name} has no audio track.")
    span = span or window(info)
    command = [FFMPEG, "-v", "error", "-nostdin"]
    if span.seek > 0:
        command += ["-ss", f"{span.seek:.6f}"]
    command += [
        "-i",
        str(info.path),
        "-map",
        "0:a:0",
        "-t",
        f"{span.length + 0.5 / float(span.fps):.6f}",
        "-af",
        "aresample=async=1:first_pts=0",
        "-c:a",
        "pcm_s16le",
        "-f",
        "s16le",
        "pipe:1",
    ]
    width = info.channels * 2

    def blocks(samples_per_block):
        position = 0
        for data in _stream(command, samples_per_block * width, f"audio from {info.path.name}"):
            data = data[: len(data) - len(data) % width]
            if data:
                block = np.frombuffer(data, dtype=np.int16).reshape(-1, info.channels)
                yield span.audio_origin + position / info.sample_rate, block
                position += len(block)

    if block_seconds is not None:
        return blocks(max(1, int(block_seconds * info.sample_rate)))
    parts = [block for _, block in blocks(info.sample_rate * 10)]
    samples = np.concatenate(parts) if parts else np.zeros((0, info.channels), dtype=np.int16)
    return span.audio_origin, samples


def waveform(samples: np.ndarray, buckets: int) -> np.ndarray:
    """Min and max per bucket, scaled to -1..1, shape ``(buckets, 2)``: what a waveform view draws."""
    mono = samples if samples.ndim == 1 else samples.astype(np.int32).sum(axis=1) / samples.shape[1]
    buckets = max(1, min(int(buckets), max(1, len(mono))))
    if len(mono) == 0:
        return np.zeros((buckets, 2), dtype=np.float32)
    edges = np.linspace(0, len(mono), buckets + 1).astype(np.int64)
    starts = np.minimum(edges[:-1], len(mono) - 1)
    low = np.minimum.reduceat(mono, starts)
    high = np.maximum.reduceat(mono, starts)
    return (np.stack([low, high], axis=1) / 32768.0).astype(np.float32)


def grab_frame(info: MediaInfo, frame: int, width: int, height: int) -> bytes | None:
    """One frame as packed RGB bytes (``width * height * 3``), or None past the end.

    For looking at a picture, not for measuring it: the scaling ignores field structure.
    """
    frame = max(0, min(int(frame), max(0, info.frame_count - 1)))
    span = window(info, float(frame / info.fps), float(1 / info.fps))
    command = [FFMPEG, "-v", "error", "-nostdin"]
    if span.seek > 0:
        command += ["-ss", f"{span.seek:.6f}"]
    command += ["-i", str(info.path), "-map", "0:v:0", "-frames:v", "1", "-vf",
                f"scale={width}:{height}:flags=bilinear,format=rgb24", "-f", "rawvideo", "pipe:1"]  # fmt: skip
    size = width * height * 3
    for data in _stream(command, size, f"a frame from {info.path.name}"):
        if len(data) == size:
            return data
    return None
