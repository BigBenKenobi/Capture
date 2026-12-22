"""Thumbnails and contact sheets for the library.

Images are written only into the session's ``previews/`` folder, through a
temporary file that is renamed into place.  The master is only ever read.
FFmpeg runs at the lowest CPU priority because recording always comes first,
and a missing FFmpeg or unreadable master gives a reason instead of an error.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from capture.library.index import probe_duration
from capture.library.layout import SessionPaths

THUMBNAIL_SIZE = (320, 240)  # 4:3 with square pixels
SHEET_CELL = (240, 180)


@dataclass(frozen=True)
class PreviewResult:
    """``path`` is the image, or None with ``reason`` saying why none was made."""

    path: Path | None
    reason: str | None = None
    created: bool = False

    def __bool__(self) -> bool:
        return self.path is not None


def _run(command: list[str], timeout: float) -> str | None:
    if shutil.which("nice"):  # recording comes first: run at the lowest CPU priority
        command = ["nice", "-n", "19", *command]
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "FFmpeg took too long and was stopped."
    except (OSError, subprocess.SubprocessError) as error:
        return f"FFmpeg could not be started: {error}"
    if result.returncode != 0:
        tail = result.stderr.decode(errors="replace").strip().splitlines()[-1:] or ["no details"]
        return f"FFmpeg failed: {tail[0]}"
    return None


def _prepare(session_root: Path | str, name: str, force: bool) -> tuple[SessionPaths, Path, PreviewResult | None]:
    paths = SessionPaths(session_root)
    target = paths.previews_dir / name
    if target.exists() and not force:
        return paths, target, PreviewResult(target)
    if not paths.master.is_file():
        return paths, target, PreviewResult(None, "The master file is missing.")
    if shutil.which("ffmpeg") is None:
        return paths, target, PreviewResult(None, "FFmpeg is not installed, so no preview image was made.")
    try:
        paths.previews_dir.mkdir(exist_ok=True)
    except OSError as error:
        return paths, target, PreviewResult(None, f"The previews folder could not be created: {error}")
    return paths, target, None


def _finish(temporary: str, target: Path, problem: str | None) -> PreviewResult:
    if problem is None and os.path.getsize(temporary) == 0:
        problem = "FFmpeg produced an empty image."
    if problem is not None:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        return PreviewResult(None, problem)
    os.replace(temporary, target)
    return PreviewResult(target, created=True)


def _temporary(target: Path) -> str:
    handle, temporary = tempfile.mkstemp(prefix=f".{target.stem}.", suffix=".tmp.jpg", dir=target.parent)
    os.close(handle)
    return temporary


def make_thumbnail(
    session_root: Path | str, at_fraction: float = 0.1, force: bool = False, timeout: float = 120
) -> PreviewResult:
    """Write previews/thumbnail.jpg from the frame ``at_fraction`` of the way through the master."""
    paths, target, early = _prepare(session_root, "thumbnail.jpg", force)
    if early is not None:
        return early
    duration = probe_duration(paths.master) or 0.0
    position = max(0.0, min(max(0.0, duration - 0.5), duration * min(max(at_fraction, 0.0), 1.0)))
    width, height = THUMBNAIL_SIZE
    temporary = _temporary(target)
    command = ["ffmpeg", "-v", "error", "-nostdin", "-y", "-threads", "1", "-ss", f"{position:.3f}"]
    command += ["-i", str(paths.master), "-map", "0:v:0", "-frames:v", "1"]
    command += ["-vf", f"yadif=mode=send_frame,scale={width}:{height}:flags=bicubic,setsar=1"]
    command += ["-q:v", "3", "-f", "image2", "-update", "1", temporary]
    return _finish(temporary, target, _run(command, timeout))


def make_contact_sheet(
    session_root: Path | str, columns: int = 4, rows: int = 4, force: bool = False, timeout: float = 600
) -> PreviewResult:
    """Write previews/contact-sheet.jpg: ``columns`` x ``rows`` frames spread evenly over the master."""
    if columns < 1 or rows < 1 or columns * rows > 100:
        return PreviewResult(None, "A contact sheet needs between 1 and 100 pictures.")
    paths, target, early = _prepare(session_root, "contact-sheet.jpg", force)
    if early is not None:
        return early
    duration = probe_duration(paths.master)
    if not duration:
        return PreviewResult(None, "The master's duration could not be read.")
    count = columns * rows
    width, height = SHEET_CELL
    # One input seek per picture: fast on long tapes because FFV1 can start decoding at any frame.
    command = ["ffmpeg", "-v", "error", "-nostdin", "-y", "-threads", "1"]
    for index in range(count):
        position = min(max(0.0, duration - 0.5), duration * (index + 0.5) / count)
        command += ["-ss", f"{position:.3f}", "-t", "1", "-i", str(paths.master)]
    chains = [
        f"[{index}:v:0]trim=end_frame=1,yadif=mode=send_frame,scale={width}:{height}:flags=bicubic,setsar=1[p{index}]"
        for index in range(count)
    ]
    layout = "|".join(f"{(index % columns) * width}_{(index // columns) * height}" for index in range(count))
    inputs = "".join(f"[p{index}]" for index in range(count))
    stack = f"{inputs}xstack=inputs={count}:layout={layout}[sheet]" if count > 1 else "[p0]null[sheet]"
    temporary = _temporary(target)
    command += ["-filter_complex", ";".join(chains + [stack]), "-map", "[sheet]", "-frames:v", "1"]
    command += ["-q:v", "4", "-f", "image2", "-update", "1", temporary]
    return _finish(temporary, target, _run(command, timeout))
