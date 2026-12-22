"""Audio measurements used by the restoration tools: levels and clipping detection."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

# A channel is reported as clipped when it reaches full scale and stays there
# for runs of consecutive samples (a single full-scale sample is not clipping).
CLIP_LEVEL_DB = -0.1
CLIP_FLAT_FACTOR = 3.0


@dataclass(frozen=True)
class ChannelLevels:
    channel: int
    peak_db: float
    rms_db: float
    flat_factor: float
    peak_count: int

    @property
    def clipped(self) -> bool:
        return self.peak_db >= CLIP_LEVEL_DB and self.flat_factor >= CLIP_FLAT_FACTOR


def _value(text: str, label: str) -> float:
    match = re.search(rf"{re.escape(label)}:\s*(-?inf|-?[\d.]+)", text)
    if not match:
        return 0.0
    return float("-inf") if "inf" in match.group(1) else float(match.group(1))


def parse_levels(log: str) -> list[ChannelLevels]:
    """Read per-channel statistics from FFmpeg's ``astats`` output."""
    levels = []
    for block in re.split(r"Channel: (?=\d)", log)[1:]:
        number = int(re.match(r"\d+", block).group())  # type: ignore[union-attr]
        block = block.split("Overall")[0]
        levels.append(
            ChannelLevels(
                number,
                _value(block, "Peak level dB"),
                _value(block, "RMS level dB"),
                _value(block, "Flat factor"),
                int(_value(block, "Peak count")),
            )
        )
    return levels


def measure_levels(
    source: Path | str,
    ffmpeg: str = "ffmpeg",
    *,
    start: float = 0.0,
    duration: float | None = None,
    filters: list[str] | None = None,
    timeout: float | None = None,
) -> list[ChannelLevels]:
    """Measure peak and RMS level of each channel, optionally after ``filters``."""
    command = [ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-loglevel", "info"]
    if start > 0:
        command += ["-ss", f"{start:.6f}"]
    if duration is not None:
        command += ["-t", f"{duration:.6f}"]
    chain = ",".join([*(filters or []), "astats=measure_overall=none"])
    command += ["-i", str(source), "-vn", "-map", "0:a:0", "-af", chain, "-f", "null", "-"]
    result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    if result.returncode != 0:
        lines = result.stderr.strip().splitlines()
        raise RuntimeError(f"The audio could not be measured: {lines[-1] if lines else 'FFmpeg failed'}")
    return parse_levels(result.stderr)


def clipping_report(levels: list[ChannelLevels]) -> str:
    """A one-line plain-language summary for the interface."""
    clipped = [level.channel for level in levels if level.clipped]
    if not levels:
        return "No audio was measured."
    if not clipped:
        return f"No clipping detected (peak {max(level.peak_db for level in levels):.1f} dB)."
    names = {1: "left", 2: "right"}
    return "Clipping detected on the " + " and ".join(names.get(c, f"channel {c}") for c in clipped) + " channel."
