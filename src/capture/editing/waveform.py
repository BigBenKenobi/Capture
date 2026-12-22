"""Audio waveform for timeline navigation: one low/high pair per video frame.

Built by decoding the master's audio once at low priority and cached in
``previews/waveform.json``.  This is a navigation aid only; it is never used
for measurement and never changes the master.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from array import array
from dataclasses import dataclass
from pathlib import Path

from capture.editing.frames import MICRO, MasterError, MasterInfo, probe_master
from capture.library._io import atomic_write_text, read_json
from capture.library.layout import SessionPaths

WAVEFORM_NAME = "waveform.json"
SCHEMA_VERSION = 1
RATE = 8000


@dataclass
class Waveform:
    """``low[i]`` and ``high[i]`` (-32768..32767) cover bucket ``i``; buckets are ``bucket_us`` long
    and bucket 0 starts at ``start_us`` on the master's own clock."""

    low: list[int]
    high: list[int]
    bucket_us: int
    start_us: int = 0

    def __len__(self) -> int:
        return len(self.low)

    def bucket_at(self, time_us: int) -> int:
        return min(max((time_us - self.start_us) // self.bucket_us, 0), max(len(self.low) - 1, 0))

    def columns(self, from_us: int, to_us: int, columns: int) -> list[tuple[int, int]]:
        """Reduce the span to ``columns`` (low, high) pairs for drawing.  Silence outside the audio."""
        result = []
        span = max(to_us - from_us, 1)
        for column in range(max(columns, 0)):
            first = (from_us + span * column // columns - self.start_us) // self.bucket_us
            last = (from_us + span * (column + 1) // columns - self.start_us - 1) // self.bucket_us
            first, last = max(first, 0), min(max(last, first), len(self.low) - 1)
            if first > last or first >= len(self.low):
                result.append((0, 0))
            else:
                result.append((min(self.low[first : last + 1]), max(self.high[first : last + 1])))
        return result

    def quiet_spans(self, threshold: int = 300, minimum_us: int = 2 * MICRO) -> list[tuple[int, int]]:
        """Spans (start_us, end_us) where the level stays under ``threshold``: likely gaps between
        programmes, offered as suggestions only."""
        spans = []
        begin = None
        for position in range(len(self.low) + 1):
            quiet = position < len(self.low) and max(-self.low[position], self.high[position]) < threshold
            if quiet and begin is None:
                begin = position
            elif not quiet and begin is not None:
                if (position - begin) * self.bucket_us >= minimum_us:
                    spans.append((self.start_us + begin * self.bucket_us, self.start_us + position * self.bucket_us))
                begin = None
        return spans


def load_waveform(session_root: Path | str, info: MasterInfo | None = None) -> Waveform | None:
    """The cached waveform if it belongs to the current master, else None."""
    paths = SessionPaths(session_root)
    stored = read_json(paths.previews_dir / WAVEFORM_NAME)
    if not isinstance(stored, dict) or stored.get("schema_version") != SCHEMA_VERSION:
        return None
    try:
        status = paths.master.stat()
        if stored["master_size"] != status.st_size or stored["master_mtime_ns"] != status.st_mtime_ns:
            return None
        return Waveform(list(stored["low"]), list(stored["high"]), int(stored["bucket_us"]), int(stored["start_us"]))
    except (OSError, KeyError, TypeError, ValueError):
        return None


def build_waveform(
    session_root: Path | str, info: MasterInfo | None = None, force: bool = False, ffmpeg: str = "ffmpeg", cancel=None
) -> Waveform:
    """Decode the master's audio to a mono overview and cache it.  ``cancel`` is a threading.Event."""
    paths = SessionPaths(session_root)
    if not force and (cached := load_waveform(session_root)) is not None:
        return cached
    info = info or probe_master(paths.master)
    if not info.has_audio:
        raise MasterError(f"{paths.master.name} has no audio.")
    bucket_us = info.frame_us
    bucket_samples = max(round(RATE * bucket_us / MICRO), 1)
    bucket_us = bucket_samples * MICRO // RATE
    command = [ffmpeg, "-v", "error", "-nostdin", "-i", str(paths.master), "-map", "0:a:0", "-vn", "-ac", "1",
               "-ar", str(RATE), "-f", "s16le", "-"]  # fmt: skip
    if shutil.which("nice"):
        command = ["nice", "-n", "15", *command]
    low: list[int] = []
    high: list[int] = []
    pending = b""
    chunk_bytes = bucket_samples * 2
    try:
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
            assert process.stdout is not None
            while True:
                if cancel is not None and cancel.is_set():
                    process.kill()
                    raise MasterError("Waveform cancelled.")
                data = process.stdout.read(chunk_bytes * 512)
                if not data:
                    break
                pending += data
                usable = len(pending) - len(pending) % chunk_bytes
                samples = array("h", pending[:usable])
                pending = pending[usable:]
                if sys.byteorder == "big":
                    samples.byteswap()
                for offset in range(0, len(samples), bucket_samples):
                    bucket = samples[offset : offset + bucket_samples]
                    low.append(min(bucket))
                    high.append(max(bucket))
            error = process.stderr.read().decode(errors="replace") if process.stderr else ""
        if process.returncode:
            raise MasterError(f"Could not read the audio of {paths.master.name}: {error.strip()}")
    except FileNotFoundError as error:
        raise MasterError(f"{ffmpeg} was not found.") from error
    if len(pending) >= 2:
        tail = array("h", pending[: len(pending) - len(pending) % 2])
        if sys.byteorder == "big":
            tail.byteswap()
        low.append(min(tail))
        high.append(max(tail))
    waveform = Waveform(low, high, bucket_us, info.audio_start_us or 0)
    try:
        atomic_write_text(
            paths.previews_dir / WAVEFORM_NAME,
            json.dumps(
                {
                    "schema": "capture.waveform",
                    "schema_version": SCHEMA_VERSION,
                    "master_size": info.size,
                    "master_mtime_ns": info.mtime_ns,
                    "bucket_us": bucket_us,
                    "start_us": waveform.start_us,
                    "low": low,
                    "high": high,
                },
                separators=(",", ":"),
            ),
        )
    except OSError:
        pass
    return waveform
