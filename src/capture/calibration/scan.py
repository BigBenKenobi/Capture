"""After-the-fact scans of a finished master that produce quality events.

The live detectors record what they saw while recording. These scans look at the saved
file itself, so every recording, including ones made before live detection existed, can
have a timeline. Scans read the master and write only ``quality-events.json`` beside the
other session evidence; they never touch the master.

What each scan can and cannot claim:

- Timestamp gaps are read from the container: **proven**.
- Clipping is counted from the samples: **proven** that the samples sit at full scale.
- Blank picture, blue screen and silence are **suspected**: a fade to black, a blue title
  card or a quiet scene look the same to a scan.
- Repeated frames are byte-identical decoded frames. On a noisy analogue source that does
  not happen by chance, but a clean digital still (a console menu) repeats legitimately,
  so they are reported as **suspected** repeated footage, not as proven capture loss.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Iterable
from fractions import Fraction
from pathlib import Path

import numpy as np

from ..events import ANALYSIS_FILE, EventLog, QualityEvent, merge_intervals, session_file, timecode
from . import end_of_tape, media

SOURCE = "master_scan"


def _event(kind, start, end, severity, certainty, confidence, message, **detail) -> QualityEvent:
    return QualityEvent(
        kind=kind,
        start=round(float(start), 3),
        end=round(float(end), 3),
        severity=severity,
        source=SOURCE,
        confidence=confidence,
        message=message,
        detail={"certainty": certainty, **detail},
    )


def _runs(flags: Iterable[bool]) -> list[tuple[int, int]]:
    """``(first index, one past last index)`` for each run of true values."""
    flags = np.asarray(list(flags) if not isinstance(flags, np.ndarray) else flags, dtype=bool)
    if len(flags) == 0:
        return []
    edges = np.flatnonzero(np.diff(np.concatenate(([False], flags, [False])).astype(np.int8)))
    return list(zip(edges[0::2].tolist(), edges[1::2].tolist(), strict=True))


def picture_events(
    conditions: list[str], fps: float, minimum_seconds: float = 2.0, start: float = 0.0
) -> list[QualityEvent]:
    """Events for sustained blank and blue-screen stretches from per-frame conditions."""
    events = []
    for condition, kind, name in (
        (end_of_tape.BLANK, "blank_video", "Blank picture"),
        (end_of_tape.BLUE, "blue_screen", "Blue screen"),
    ):
        for first, stop in _runs([value == condition for value in conditions]):
            length = (stop - first) / fps
            if length < minimum_seconds:
                continue
            # A couple of seconds could be a fade; a minute of it is very unlikely to be programme.
            confidence = round(min(0.95, 0.4 + 0.55 * min(1.0, length / 60.0)), 2)
            events.append(
                _event(
                    kind,
                    start + first / fps,
                    start + stop / fps,
                    "warning" if length >= 10 else "info",
                    "suspected",
                    confidence,
                    f"{name} for {length:.1f} s. This may be a gap between recordings, a fade, or the end of the tape.",
                    frames=stop - first,
                )
            )
    return events


def scan_picture(
    info: media.MediaInfo, minimum_seconds: float = 2.0, progress: Callable[[float], None] | None = None
) -> list[QualityEvent]:
    """Find blank and blue-screen stretches. Decodes the whole recording at a tiny size."""
    conditions = []
    total = max(1, info.frame_count)
    for index, frame in enumerate(media.read_frames(info, width=64, height=48, pixel_format="yuv444p")):
        luma, blue, red = frame[0], frame[1], frame[2]
        conditions.append(
            end_of_tape.classify_picture(
                float(luma.mean()),
                float(blue.mean()),
                float(red.mean()),
                float(luma.std()),
                max(float(blue.std()), float(red.std())),
            )
        )
        if progress and index % 250 == 0:
            progress(index / total)
    return picture_events(conditions, float(info.fps), minimum_seconds)


def scan_audio(
    info: media.MediaInfo,
    silence_dbfs: float = -60.0,
    silence_seconds: float = 5.0,
    clip_run: int = 3,
    progress: Callable[[float], None] | None = None,
) -> list[QualityEvent]:
    """Find clipping (runs of full-scale samples) and sustained silence."""
    if not info.has_audio:
        return []
    rate = info.sample_rate
    block = rate // 10  # 100 ms.
    quiet_blocks: list[bool] = []
    clip_spans: list[tuple[float, float]] = []
    clipped_samples = 0
    limit = 32768 * 10 ** (silence_dbfs / 20.0)
    origin = None
    carry = np.zeros((0, info.channels), dtype=np.int16)
    position = 0
    for moment, samples in media.read_audio(info, block_seconds=10.0):
        if origin is None:
            origin = moment
        full = (samples >= 32767) | (samples <= -32768)
        if full.any():
            for channel in range(info.channels):
                for first, stop in _runs(full[:, channel]):
                    if stop - first >= clip_run:
                        clipped_samples += stop - first
                        clip_spans.append((moment + first / rate, moment + stop / rate))
        data = np.concatenate([carry, samples]) if len(carry) else samples
        usable = len(data) - len(data) % block
        if usable:
            blocks = data[:usable].astype(np.float64).reshape(-1, block, info.channels)
            quiet_blocks += (np.sqrt((blocks**2).mean(axis=(1, 2))) < limit).tolist()
        carry = data[usable:]
        position += len(samples)
        if progress and info.duration:
            progress(min(1.0, position / rate / info.duration))
    events = []
    for first, stop in merge_intervals(clip_spans, gap=1.0):
        events.append(
            _event(
                "audio_clipping",
                first,
                stop,
                "warning",
                "proven",
                1.0,
                "Audio reaches full scale here; the input level was too high for this passage.",
            )
        )
    if events:
        events[0].detail["clipped_samples_total"] = clipped_samples
    for first, stop in _runs(quiet_blocks):
        length = (stop - first) * 0.1
        if length >= silence_seconds:
            begin = (origin or 0.0) + first * 0.1
            events.append(
                _event(
                    "audio_silence",
                    max(0.0, begin),
                    begin + length,
                    "warning" if length >= 30 else "info",
                    "suspected",
                    round(min(0.9, 0.3 + 0.6 * min(1.0, length / 60.0)), 2),
                    f"No sound above {silence_dbfs:.0f} dBFS for {length:.1f} s. This may be a silent "
                    "passage, a gap between recordings or a lost audio connection.",
                )
            )
    return events


def scan_timestamps(info: media.MediaInfo) -> list[QualityEvent]:
    """Find gaps and backward steps in the video timestamps stored in the container."""
    try:
        output = subprocess.run(
            [
                media.FFPROBE,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "packet=pts_time",
                "-of",
                "csv=p=0",
                str(info.path),
            ],
            capture_output=True,
            check=True,
        ).stdout.decode()
    except (OSError, subprocess.CalledProcessError) as error:
        raise media.MediaError(f"Timestamps of {info.path.name} could not be read.") from error
    stamps = []
    for line in output.splitlines():
        try:
            stamps.append(float(line.strip().strip(",")))
        except ValueError:
            continue
    return timestamp_events(stamps, float(1 / info.fps), info.video_start)


def timestamp_events(
    stamps: list[float], period: float, origin: float = 0.0, tolerance: float = 0.0015
) -> list[QualityEvent]:
    """Events for frame-to-frame steps that are not one frame period (within container rounding)."""
    events = []
    times = np.asarray(stamps, dtype=np.float64)
    if len(times) < 2:
        return events
    steps = np.diff(times)
    for index in np.flatnonzero(np.abs(steps - period) > tolerance):
        step = float(steps[index])
        missing = int(round(step / period)) - 1
        where = float(times[index] - origin)
        if step <= 0:
            message = f"Video timestamps step backwards by {abs(step) * 1000:.0f} ms."
        elif missing >= 1:
            message = (
                f"Gap of {step * 1000:.0f} ms between consecutive frames: about {missing} "
                f"frame{'s' if missing != 1 else ''} missing from the master."
            )
        else:
            message = f"Irregular frame spacing of {step * 1000:.1f} ms (expected {period * 1000:.1f} ms)."
        events.append(
            _event(
                "timestamp_discontinuity",
                where,
                max(where, where + step),
                "severe" if missing >= 1 or step <= 0 else "warning",
                "proven",
                1.0,
                message,
                step_seconds=round(step, 6),
                frames_missing=max(0, missing),
            )
        )
    return events


def repeated_frame_events(framehash: Path, stream: int = 0, origin: float | None = None) -> list[QualityEvent]:
    """Runs of byte-identical consecutive frames, from a session's ``decoded.framehash`` evidence."""
    base = None
    previous = None
    run_start = None
    run_length = 0
    first_time = None
    events = []

    def close(end_time):
        nonlocal run_start, run_length
        if run_start is not None and run_length >= 1:
            events.append(
                _event(
                    "repeated_frames",
                    run_start,
                    end_time,
                    "info" if run_length < 3 else "warning",
                    "suspected",
                    round(min(0.9, 0.5 + 0.1 * run_length), 2),
                    f"{run_length} frame{'s' if run_length != 1 else ''} identical to the frame before. "
                    "On tape this suggests repeated footage; on a clean digital still it is normal.",
                    repeated_frames=run_length,
                )
            )
        run_start, run_length = None, 0

    last_time = 0.0
    with Path(framehash).open() as source:
        for line in source:
            if line.startswith("#tb "):
                index, value = line[4:].split(":")
                if int(index) == stream:
                    base = Fraction(value.strip())
                continue
            if not line.strip() or line.startswith("#"):
                continue
            parts = [part.strip() for part in line.split(",")]
            if int(parts[0]) != stream or base is None:
                continue
            moment = float(int(parts[2]) * base)
            if first_time is None:
                first_time = moment if origin is None else origin
            moment -= first_time
            if parts[5] == previous:
                if run_start is None:
                    run_start = moment
                run_length += 1
            else:
                close(moment)
            previous = parts[5]
            last_time = moment
    close(last_time)
    return events


def scan_session(
    session,
    master: str = "master.mkv",
    picture: bool = True,
    audio: bool = True,
    progress: Callable[[str, float], None] | None = None,
    save: bool = True,
) -> EventLog:
    """Run every scan on a session's master and save the result as ``quality-events.json``.

    Rerunning replaces the previous scan's events only; live-detector events and bookmarks
    are separate files and are left alone.
    """
    session = Path(session)
    info = media.probe(session / master)

    def stage(name):
        return (lambda fraction: progress(name, fraction)) if progress else None

    log = EventLog(timebase="master")
    log.extend(scan_timestamps(info))
    framehash = session_file(session, "decoded.framehash")
    if framehash.exists():
        log.extend(repeated_frame_events(framehash))
    if audio:
        log.extend(scan_audio(info, progress=stage("audio")))
    if picture:
        log.extend(scan_picture(info, progress=stage("picture")))
    log.extra["scanned"] = {
        "master": master,
        "duration_seconds": round(info.duration, 3),
        "picture": picture,
        "audio": audio,
        "summary": f"{len(log)} events up to {timecode(info.duration)}",
    }
    if save:
        log.save(session_file(session, ANALYSIS_FILE))
    return log
