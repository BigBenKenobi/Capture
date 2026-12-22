"""Measure how fast each deinterlacer runs on this computer."""

from __future__ import annotations

import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from capture.conversion.capabilities import Tools
from capture.restoration.deinterlace import FFMPEG_METHODS, RATES, Deinterlace, ffmpeg_filter


@dataclass(frozen=True)
class BenchmarkResult:
    method: str
    rate: str
    frames: int
    seconds: float
    error: str = ""

    @property
    def frames_per_second(self) -> float:
        return self.frames / self.seconds if self.seconds > 0 else 0.0


def benchmark_deinterlacers(
    source: Path | str,
    field_order: str,
    *,
    tools: Tools | None = None,
    start: float = 0.0,
    seconds: float = 10.0,
    methods=FFMPEG_METHODS,
    rates=RATES,
) -> list[BenchmarkResult]:
    """Decode ``seconds`` of the master through each deinterlacer and time it.

    The figures include decoding the master, so they compare methods on this
    computer rather than measure a filter in isolation.
    """
    tools = tools or Tools.from_environment()
    results = []
    for method in methods:
        for rate in rates:
            chain = f"setfield={field_order}," + ffmpeg_filter(Deinterlace(method=method, rate=rate), field_order)
            command = [
                tools.ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-nostats",
                "-loglevel",
                "error",
                "-progress",
                "pipe:1",
            ]
            command += ["-ss", f"{start:.3f}", "-t", f"{seconds:.3f}", "-i", str(source), "-an", "-vf", chain]
            command += ["-fps_mode", "passthrough", "-f", "null", "-"]
            begun = time.monotonic()
            try:
                run = subprocess.run(command, capture_output=True, text=True, timeout=max(120.0, seconds * 60))
            except (OSError, subprocess.SubprocessError) as error:
                results.append(BenchmarkResult(method, rate, 0, 0.0, str(error)))
                continue
            elapsed = time.monotonic() - begun
            counts = re.findall(r"^frame=(\d+)", run.stdout, flags=re.M)
            problem = "" if run.returncode == 0 else (run.stderr.strip().splitlines() or ["FFmpeg failed"])[-1]
            results.append(BenchmarkResult(method, rate, int(counts[-1]) if counts else 0, elapsed, problem))
    return results
