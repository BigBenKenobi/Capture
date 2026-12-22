"""Timeline arithmetic for the editing screen: timecodes, zoom and frame stepping.

No drawing happens here.  The widget asks this model which frames are visible
and where a frame sits in pixels, so the arithmetic is tested without Qt.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from fractions import Fraction


def parse_rate(rate: str | Fraction | int) -> Fraction:
    if isinstance(rate, (Fraction, int)):
        return Fraction(rate)
    return Fraction(str(rate).replace(":", "/")) if rate else Fraction(25)


def frame_to_seconds(frame: int, rate) -> Fraction:
    return Fraction(frame) / parse_rate(rate)


def frame_to_timecode(frame: int, rate) -> str:
    """Non-drop ``HH:MM:SS:FF``; frames are counted at the rounded-up whole rate (25 for PAL)."""
    base = -(-parse_rate(rate).numerator // parse_rate(rate).denominator)
    frame = max(0, int(frame))
    seconds, frames = divmod(frame, base)
    return f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}:{frames:02d}"


def timecode_to_frame(text: str, rate) -> int:
    """Accept ``HH:MM:SS:FF``, ``MM:SS:FF``, ``SS:FF`` or a bare frame number."""
    base = -(-parse_rate(rate).numerator // parse_rate(rate).denominator)
    parts = [part.strip() for part in text.replace(";", ":").split(":")]
    if not all(part.isdigit() for part in parts) or not 1 <= len(parts) <= 4:
        raise ValueError(f"{text!r} is not a timecode (use HH:MM:SS:FF).")
    numbers = [int(part) for part in parts]
    if len(numbers) == 1:
        return numbers[0]
    frames = numbers.pop()
    if frames >= base:
        raise ValueError(f"The frame part of {text!r} must be below {base}.")
    seconds = 0
    for number in numbers:
        seconds = seconds * 60 + number
    return seconds * base + frames


def next_marker(frame: int, markers: list[int]) -> int | None:
    position = bisect_right(markers, frame)
    return markers[position] if position < len(markers) else None


def previous_marker(frame: int, markers: list[int]) -> int | None:
    position = bisect_left(markers, frame)
    return markers[position - 1] if position else None


@dataclass
class TimelineView:
    """Which frames a timeline of ``width`` pixels shows, and the playhead position."""

    total_frames: int
    width: int = 1000
    start: float = 0.0
    frames_per_pixel: float = 0.0
    playhead: int = 0

    MIN_FRAMES_PER_PIXEL = 1 / 16  # deepest zoom: one frame is 16 pixels wide

    def __post_init__(self) -> None:
        if self.frames_per_pixel <= 0:
            self.zoom_to_fit()

    # ------------------------------------------------------------------ zoom
    @property
    def fit(self) -> float:
        return max(self.total_frames, 1) / max(self.width, 1)

    @property
    def visible_frames(self) -> float:
        return self.frames_per_pixel * self.width

    @property
    def end(self) -> float:
        return min(self.start + self.visible_frames, float(self.total_frames))

    def _clamp(self) -> None:
        self.frames_per_pixel = min(
            max(self.frames_per_pixel, self.MIN_FRAMES_PER_PIXEL), max(self.fit, self.MIN_FRAMES_PER_PIXEL)
        )
        self.start = min(max(self.start, 0.0), max(self.total_frames - self.visible_frames, 0.0))

    def zoom_to_fit(self) -> None:
        self.frames_per_pixel = self.fit
        self.start = 0.0
        self._clamp()

    def zoom(self, factor: float, around_frame: float | None = None) -> None:
        """``factor`` above 1 zooms in.  The frame under the pointer stays where it is."""
        anchor = self.playhead if around_frame is None else around_frame
        offset = (anchor - self.start) / self.frames_per_pixel
        self.frames_per_pixel /= factor
        self._clamp()
        self.start = anchor - offset * self.frames_per_pixel
        self._clamp()

    def zoom_to_range(self, first: int, last: int, margin: float = 0.05) -> None:
        span = max(last - first, 1)
        self.frames_per_pixel = span * (1 + 2 * margin) / max(self.width, 1)
        self._clamp()
        self.start = first - span * margin
        self._clamp()

    def resize(self, width: int) -> None:
        was_fit = abs(self.frames_per_pixel - self.fit) < 1e-9
        self.width = max(int(width), 1)
        if was_fit:
            self.zoom_to_fit()
        self._clamp()

    def scroll(self, frames: float) -> None:
        self.start += frames
        self._clamp()

    # -------------------------------------------------------------- mapping
    def x_of(self, frame: float) -> float:
        return (frame - self.start) / self.frames_per_pixel

    def frame_at(self, x: float) -> int:
        frame = int(self.start + x * self.frames_per_pixel)
        return min(max(frame, 0), max(self.total_frames - 1, 0))

    # ------------------------------------------------------------ navigation
    def seek(self, frame: int, follow: bool = True) -> int:
        self.playhead = min(max(int(frame), 0), max(self.total_frames - 1, 0))
        if follow and not self.start <= self.playhead < self.start + self.visible_frames:
            self.start = self.playhead - self.visible_frames / 2
            self._clamp()
        return self.playhead

    def step(self, frames: int = 1) -> int:
        """Move the playhead by whole frames (negative steps go back)."""
        return self.seek(self.playhead + frames)

    def step_seconds(self, seconds: float, rate) -> int:
        return self.seek(self.playhead + round(seconds * parse_rate(rate)))
